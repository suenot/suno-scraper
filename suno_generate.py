#!/usr/bin/env python3
"""Generate songs on Suno from a draft lyrics file (camoufox session).

Reads a draft markdown file (# Title / ## Style of Music: ... / lyrics) and
drives the suno.com/create UI to submit each generation — the site solves
its own anti-bot captcha, which a raw API POST cannot (it returns
422 token_validation_failed). One generation = 2 clips, the concurrency
limit on free accounts, so batches run one at a time. Each batch can use a
different style so you get variety to pick from. Finished clips are polled
via the API and downloaded straight into the library.

Usage:
    python suno_generate.py --draft path/to/song.md            # all credits
    python suno_generate.py --draft path/to/song.md --count 1  # one batch
"""

import argparse
import json
import sys
import time
from pathlib import Path

from suno_scraper import (
    DEFAULT_LIBRARY,
    Camoufox,
    FETCH_JS,
    TokenCatcher,
    ensure_logged_in,
    log,
    save_clip,
)

API_BASE = "https://studio-api.prod.suno.com"
DEFAULT_PROFILE = Path(__file__).resolve().parent / ".profile"
CREDITS_PER_GENERATION = 10  # one generation = 2 clips on the free plan
POLL_INTERVAL_S = 10
BATCH_TIMEOUT_S = 900

# Style rotation for variety; the draft's own style always goes first
EXTRA_STYLES = [
    "fun children's rock, punk-pop, balalaika-punk, energetic, funny",
    "ska-punk, brass section, upbeat, funny children song",
    "swing jazz, big band, playful, cartoon chase, children song",
    "folk rock, accordion, fast, energetic, children song",
    "surf rock, retro, playful, children song",
    "synth-pop, bouncy, kids cartoon theme, funny",
]

LYRICS_SEL = "textarea[data-testid='lyrics-textarea']"
STYLES_SEL = "textarea[maxlength='1000']"  # the custom-mode styles box (unique maxlength)
TITLE_SEL = "input[placeholder='Song Title (Optional)']"
CREATE_SEL = "button[aria-label='Create song']"

# React-compatible value setter: bypasses React's synthetic value tracking so
# the typed text actually registers (a plain .value = ... is ignored by React)
REACT_FILL_JS = """
({ selector, value }) => {
  const el = document.querySelector(selector);
  if (!el) return false;
  const proto = el.tagName === 'TEXTAREA'
    ? window.HTMLTextAreaElement.prototype
    : window.HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return el.value === value;
}
"""


def parse_draft(path: Path):
    title, style, lyrics_lines = None, None, []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# ") and title is None:
            title = line[2:].strip()
        elif line.lower().startswith("## style of music:"):
            style = line.split(":", 1)[1].strip()
        elif line.startswith("#"):
            continue  # subtitle/description headers are not lyrics
        else:
            lyrics_lines.append(line)
    lyrics = "\n".join(lyrics_lines).strip()
    if not title or not lyrics:
        sys.exit(f"Draft {path} must contain '# Title' and lyrics")
    return title, style, lyrics


def api_get(page, catcher, path):
    res = page.evaluate(FETCH_JS, {"url": API_BASE + path, "token": catcher.fresh()})
    if res["status"] != 200:
        raise RuntimeError(f"GET {path} -> {res['status']}: {res['body'][:300]}")
    return json.loads(res["body"])


def credits_left(page, catcher) -> int:
    return int(api_get(page, catcher, "/api/billing/info/").get("total_credits_left", 0))


def react_fill(page, selector: str, value: str) -> bool:
    return bool(page.evaluate(REACT_FILL_JS, {"selector": selector, "value": value}))


def submit_generation(page, style: str, lyrics: str, title: str, timeout_s: int = 60):
    """Drive the create UI for one generation; return new clip ids.

    Intercepts the POST /api/generate response (the site adds the captcha
    token we cannot forge) to read the clip ids it creates.
    """
    captured = {}

    def on_response(resp):
        if "/api/generate" in resp.url and resp.request.method == "POST":
            try:
                data = resp.json()
            except Exception:
                return
            for c in data.get("clips", []):
                if "id" in c:
                    captured[c["id"]] = c

    page.goto("https://suno.com/create", wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_selector(LYRICS_SEL, state="attached", timeout=30_000)
    page.wait_for_timeout(3000)

    # ensure custom (Advanced) mode so lyrics + styles boxes are the active ones
    adv = page.locator("button:has-text('Advanced')").first
    if adv.count():
        adv.click()
        page.wait_for_timeout(2000)

    if not react_fill(page, LYRICS_SEL, lyrics):
        raise RuntimeError("could not fill lyrics box")
    if not react_fill(page, STYLES_SEL, style):
        raise RuntimeError("could not fill styles box")
    # set the title so all clips/versions of this draft share one library folder
    if not react_fill(page, TITLE_SEL, title):
        log("  warning: could not set title, Suno will auto-name clips")
    page.wait_for_timeout(1500)

    create = page.locator(CREATE_SEL)
    deadline = time.time() + 20
    while time.time() < deadline and create.is_disabled():
        page.wait_for_timeout(500)
    if create.is_disabled():
        raise RuntimeError("Create button stayed disabled (form not accepted)")

    page.on("response", on_response)
    try:
        create.click()
        deadline = time.time() + timeout_s
        while time.time() < deadline and not captured:
            page.wait_for_timeout(1000)
    finally:
        page.remove_listener("response", on_response)
    return list(captured.keys())


def wait_for_clips(page, catcher, clip_ids):
    """Poll until every clip is complete (or errored). Returns clips by id."""
    deadline = time.time() + BATCH_TIMEOUT_S
    done = {}
    while time.time() < deadline and len(done) < len(clip_ids):
        for cid in clip_ids:
            if cid in done:
                continue
            try:
                clip = api_get(page, catcher, f"/api/clip/{cid}")
            except RuntimeError:
                continue
            status = clip.get("status")
            if status in ("complete", "error"):
                done[cid] = clip
                log(f"    clip {cid[:8]}: {status}"
                    + (f" ({clip.get('metadata', {}).get('duration', 0):.0f}s)"
                       if status == "complete" else ""))
        if len(done) < len(clip_ids):
            page.wait_for_timeout(POLL_INTERVAL_S * 1000)
    for cid in clip_ids:
        if cid not in done:
            log(f"    clip {cid[:8]}: timed out after {BATCH_TIMEOUT_S}s")
    return done


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate songs on Suno from a draft")
    ap.add_argument("--draft", required=True, help="draft .md file (# Title, ## Style of Music:, lyrics)")
    ap.add_argument("--count", type=int, default=0, help="number of generations (0 = spend all credits)")
    ap.add_argument("--styles", default="", help="semicolon-separated styles to rotate (overrides built-ins)")
    ap.add_argument("--library", default=str(DEFAULT_LIBRARY),
                    help="download finished songs here (default: ./library)")
    ap.add_argument("--profile", default=str(DEFAULT_PROFILE), help="browser profile dir")
    ap.add_argument("--headless", action="store_true", default=True, help="run headless (default)")
    args = ap.parse_args()

    library = Path(args.library)
    library.mkdir(parents=True, exist_ok=True)
    title, draft_style, lyrics = parse_draft(Path(args.draft))
    if args.styles:
        styles = [s.strip() for s in args.styles.split(";") if s.strip()]
    else:
        styles = ([draft_style] if draft_style else []) + EXTRA_STYLES
    log(f"Song: {title!r} ({len(lyrics)} chars of lyrics)")

    with Camoufox(
        headless=args.headless,
        persistent_context=True,
        user_data_dir=str(args.profile),
        humanize=True,
        window=(1440, 900),
    ) as ctx:
        page = ctx.new_page()
        catcher = TokenCatcher(page)
        if not ensure_logged_in(page, catcher, True):
            sys.exit(1)

        credits = credits_left(page, catcher)
        possible = credits // CREDITS_PER_GENERATION
        n = min(args.count, possible) if args.count else possible
        log(f"Credits: {credits} -> {possible} generations possible, running {n}")
        if n <= 0:
            sys.exit("Not enough credits")

        results = []
        for i in range(n):
            style = styles[i % len(styles)]
            log(f"\n[{i + 1}/{n}] style: {style}")
            try:
                clip_ids = submit_generation(page, style, lyrics, title)
            except RuntimeError as e:
                log(f"  generation failed: {e}")
                break
            if not clip_ids:
                log("  no clips returned (captcha or UI change?), stopping")
                break
            log(f"  submitted, clips: {', '.join(c[:8] for c in clip_ids)}")
            done = wait_for_clips(page, catcher, clip_ids)
            for cid, clip in done.items():
                status = clip.get("status")
                if status == "complete":
                    saved = save_clip(ctx, clip, library)
                    log(f"    clip {cid[:8]} saved to library: {saved}")
                results.append((style, cid, status))

        log("\n=== Results ===")
        for style, cid, status in results:
            log(f"  [{status}] https://suno.com/song/{cid}  ({style})")
        log(f"Credits left: {credits_left(page, catcher)}")
        log("Like the good ones on suno.com, then run suno_scraper.py to pull them.")


if __name__ == "__main__":
    main()
