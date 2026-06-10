#!/usr/bin/env python3
"""Download your liked songs from Suno — audio and lyrics.

Uses Camoufox (anti-detect Firefox) with a persistent browser profile.
Songs are organized one folder per song, with versioned lyrics and audio:

    library/<song-slug>/
        lyrics/v01.md, v02--<id>.md, ...   lyric versions
        audio/v02--<id>.mp3, ...           audio versions
        meta.json                          Suno clip id -> files mapping

Identical lyrics are not duplicated: if a clip's lyrics match an already
saved version, meta.json just points to the existing file. The script is
idempotent — already downloaded clips are skipped, so you can re-run it
after liking new songs.

First run (a browser window opens — log in to suno.com):
    python suno_scraper.py
After that the session persists in the profile and you can run headless:
    python suno_scraper.py --headless
"""

import argparse
import json
import re
import sys
import time
import unicodedata
from pathlib import Path

try:
    from camoufox.sync_api import Camoufox
    from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1
    from mutagen.mp3 import MP3
except ImportError:
    sys.exit(
        "Dependencies are not installed. Run:\n"
        "  pip install -r requirements.txt\n"
        "  python -m camoufox fetch"
    )

DEFAULT_LIBRARY = Path.cwd() / "library"
DEFAULT_PROFILE = Path(__file__).resolve().parent / ".profile"

# Known Suno internal API endpoints (tried in order)
API_BASES = [
    "https://studio-api.prod.suno.com/api/feed/v2",
    "https://studio-api.prod.suno.com/api/feed/",
    "https://studio-api.suno.ai/api/feed/v2",
    "https://studio-api.suno.ai/api/feed/",
]
MAX_PAGES = 200
TOKEN_MAX_AGE_S = 45  # Clerk JWTs are short-lived (~60s)

CLERK_TOKEN_JS = """
async () => {
  try { return await window.Clerk?.session?.getToken(); }
  catch (e) { return null; }
}
"""

FETCH_JS = """
async ({ url, token }) => {
  try {
    const r = await fetch(url, { headers: { Authorization: `Bearer ${token}` } });
    return { status: r.status, body: await r.text() };
  } catch (e) {
    return { status: 0, body: String(e) };
  }
}
"""


def log(msg: str) -> None:
    print(msg, flush=True)


class TokenCatcher:
    """Captures the Clerk JWT from the site's own API requests.

    Suno no longer exposes a global `window.Clerk`, so the reliable way to
    get a token is to watch outgoing requests for an Authorization header.
    """

    def __init__(self, page):
        self.page = page
        self.token = None
        self.ts = 0.0
        page.on("request", self._on_request)

    def _on_request(self, request):
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            self.token = auth[7:]
            self.ts = time.time()

    def fresh(self):
        if self.token and time.time() - self.ts < TOKEN_MAX_AGE_S:
            return self.token
        # Legacy path, in case window.Clerk is available
        try:
            token = self.page.evaluate(CLERK_TOKEN_JS)
            if token:
                return token
        except Exception:
            pass
        # A reload makes the site issue fresh authorized API calls
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=60_000)
        except Exception:
            pass
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.token and time.time() - self.ts < TOKEN_MAX_AGE_S:
                return self.token
            self.page.wait_for_timeout(500)
        return self.token


def slugify(title: str) -> str:
    """'МОЯ ПЕ́СНЯ!' -> 'моя-песня'. Keeps unicode letters, drops accents."""
    t = unicodedata.normalize("NFC", title)
    t = "".join(ch for ch in t if not (0x0300 <= ord(ch) <= 0x036F))
    t = t.lower()
    t = re.sub(r"[^\w\s-]", "", t)
    t = re.sub(r"[\s_]+", "-", t.strip())
    t = re.sub(r"-{2,}", "-", t).strip("-")
    return t or "untitled"


def normalize_lyrics(text: str) -> str:
    """Normalize lyrics for version comparison."""
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("```"):
            continue
        lines.append(re.sub(r"\s+", " ", s).casefold())
    return "\n".join(lines)


def existing_lyrics_index(lyrics_dir: Path) -> dict:
    index = {}
    for f in sorted(lyrics_dir.glob("*.md")):
        try:
            index[normalize_lyrics(f.read_text(encoding="utf-8"))] = f.name
        except OSError:
            continue
    return index


def next_version(folder: Path) -> int:
    mx = 0
    for sub in ("lyrics", "audio"):
        d = folder / sub
        if not d.is_dir():
            continue
        for f in d.iterdir():
            m = re.match(r"v(\d+)", f.name)
            if m:
                mx = max(mx, int(m.group(1)))
    return mx + 1


def extract_clips(data) -> list:
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict) and "id" in c]
    if isinstance(data, dict):
        for key in ("clips", "results", "items"):
            v = data.get(key)
            if isinstance(v, list):
                return [c for c in v if isinstance(c, dict) and "id" in c]
    return []


def ensure_logged_in(page, catcher: TokenCatcher, headless: bool, login_timeout_s: int = 300) -> bool:
    """Logged in == the site itself makes Bearer-authorized API calls.

    Cookie/Clerk-global checks are unreliable on suno.com (e.g. __client_uat
    holds a timestamp even when logged out), so we watch real traffic instead.
    A logged-out /me also redirects to the homepage.
    """
    try:
        page.goto("https://suno.com/me", wait_until="domcontentloaded", timeout=60_000)
    except Exception:
        pass
    deadline = time.time() + 15
    while time.time() < deadline:
        if catcher.token:
            return True
        page.wait_for_timeout(1000)
    if headless:
        log("No session found. Run without --headless and log in to suno.com.")
        return False
    log("Please log in to suno.com in the browser window (waiting up to 5 min)...")
    deadline = time.time() + login_timeout_s
    while time.time() < deadline:
        if catcher.token:
            log("Logged in; session saved to the profile.")
            try:
                page.goto("https://suno.com/me", wait_until="domcontentloaded", timeout=60_000)
            except Exception:
                pass
            page.wait_for_timeout(3000)
            return True
        page.wait_for_timeout(2000)
    log("Timed out waiting for login.")
    return False


def fetch_liked_via_api(page, catcher: TokenCatcher, liked_only: bool = True):
    """Primary path: call Suno's API from the page context with a Clerk JWT."""
    try:
        if not catcher.fresh():
            return None
        for base in API_BASES:
            clips = _paginate(page, catcher, base, liked_only)
            if clips is not None:
                return clips
    except Exception as e:
        log(f"  API path failed: {e}")
    return None


def _paginate(page, catcher: TokenCatcher, base: str, liked_only: bool):
    all_clips, n, retries = [], 0, 0
    while n < MAX_PAGES:
        token = catcher.fresh()
        if not token:
            return None
        sep = "&" if "?" in base else "?"
        liked = "is_liked=true&" if liked_only else ""
        url = f"{base}{sep}{liked}page={n}"
        res = page.evaluate(FETCH_JS, {"url": url, "token": token})
        if res["status"] == 429:  # rate limited — back off and retry the same page
            retries += 1
            if retries > 5:
                return all_clips or None
            wait = 5 * retries
            log(f"  429 rate limit, waiting {wait}s...")
            page.wait_for_timeout(wait * 1000)
            continue
        if res["status"] != 200:
            return None if n == 0 else all_clips
        retries = 0
        try:
            data = json.loads(res["body"])
        except json.JSONDecodeError:
            return None if n == 0 else all_clips
        clips = extract_clips(data)
        if not clips:
            break
        all_clips.extend(clips)
        log(f"  API {base.split('/api/')[1]} page {n}: +{len(clips)} (total {len(all_clips)})")
        # NB: num_total_results is NOT the clip count (it undercounts);
        # has_more is the reliable pagination signal
        if isinstance(data, dict) and data.get("has_more") is False:
            break
        n += 1
        page.wait_for_timeout(1000)  # be gentle with the API
    return all_clips


def fetch_liked_via_scroll(page, liked_only: bool = True, max_idle: int = 6):
    """Fallback: scroll the likes page and intercept feed responses."""
    clips = {}

    def on_response(resp):
        if "/api/feed" not in resp.url and "/api/clips" not in resp.url:
            return
        try:
            data = resp.json()
        except Exception:
            return
        for c in extract_clips(data):
            clips[c["id"]] = c

    page.on("response", on_response)
    try:
        for nav_url in ("https://suno.com/me?liked=true", "https://suno.com/me"):
            try:
                page.goto(nav_url, wait_until="domcontentloaded", timeout=60_000)
            except Exception:
                continue
            page.wait_for_timeout(4000)
            idle = 0
            while idle < max_idle:
                before = len(clips)
                page.mouse.wheel(0, 6000)
                page.evaluate("() => window.scrollBy(0, 6000)")
                page.wait_for_timeout(1500)
                idle = idle + 1 if len(clips) == before else 0
            if clips:
                break
    finally:
        page.remove_listener("response", on_response)
    if liked_only:
        return [c for c in clips.values() if c.get("is_liked")]
    return list(clips.values())


def build_lyrics_md(title: str, style: str, clip: dict, lyrics_text: str) -> str:
    created = (clip.get("created_at") or "")[:10]
    lines = [f"# {title}", ""]
    if style:
        lines.append(f"## Style of Music: {style}")
    suffix = f" ({created})" if created else ""
    lines.append(f"## Suno: https://suno.com/song/{clip['id']}{suffix}")
    lines += ["", lyrics_text, ""]
    return "\n".join(lines)


def cover_url(clip: dict) -> str:
    return (
        clip.get("image_large_url")
        or clip.get("image_url")
        or f"https://cdn2.suno.ai/image_large_{clip['id']}.jpeg"
    )


def ensure_id3(ctx, clip: dict, mp3_path: Path) -> bool:
    """Embed title/artist and the Suno cover art into the mp3. Idempotent:
    returns True only if tags were actually added."""
    if mp3_path.suffix != ".mp3" or not mp3_path.exists():
        return False
    try:
        audio = MP3(mp3_path, ID3=ID3)
    except Exception:
        return False
    if audio.tags and audio.tags.getall("APIC"):
        return False
    if audio.tags is None:
        audio.add_tags()
    title = (clip.get("title") or "").strip()
    if title:
        audio.tags.setall("TIT2", [TIT2(encoding=3, text=title)])
    artist = (clip.get("display_name") or "").strip()
    if artist:
        audio.tags.setall("TPE1", [TPE1(encoding=3, text=artist)])
    audio.tags.setall("TALB", [TALB(encoding=3, text="Suno")])
    try:
        resp = ctx.request.get(cover_url(clip), timeout=60_000)
        if resp.status == 200:
            audio.tags.setall(
                "APIC",
                [APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=resp.body())],
            )
    except Exception:
        pass
    audio.save()
    return True


def download(ctx, url: str, dest: Path, attempts: int = 3) -> bool:
    tmp = dest.with_suffix(dest.suffix + ".part")
    for i in range(attempts):
        try:
            resp = ctx.request.get(url, timeout=180_000)
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            tmp.write_bytes(resp.body())
            tmp.rename(dest)
            return True
        except Exception as e:
            log(f"    download attempt {i + 1}/{attempts} failed: {e}")
            time.sleep(2 * (i + 1))
    tmp.unlink(missing_ok=True)
    return False


def save_clip(ctx, clip: dict, library: Path) -> str:
    clip_id = clip["id"]
    title = (clip.get("title") or "").strip() or f"untitled-{clip_id[:8]}"
    slug = slugify(title)
    folder = library / slug
    lyrics_dir, audio_dir = folder / "lyrics", folder / "audio"
    lyrics_dir.mkdir(parents=True, exist_ok=True)
    audio_dir.mkdir(parents=True, exist_ok=True)

    meta_path = folder / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        meta = {"title": title, "slug": slug, "clips": {}}
    meta.setdefault("clips", {})

    entry = meta["clips"].get(clip_id, {})
    have_lyrics = entry.get("lyrics") and (folder / entry["lyrics"]).exists()
    have_audio = entry.get("audio") and (folder / entry["audio"]).exists()
    if have_lyrics and have_audio:
        # backfill ID3 tags/cover for files downloaded by older versions
        if ensure_id3(ctx, clip, folder / entry["audio"]):
            return "tagged"
        return "skip"

    md = clip.get("metadata") or {}
    lyrics_text = (md.get("prompt") or clip.get("lyrics") or "").strip()
    style = (md.get("tags") or "").strip()
    version = entry.get("version") or next_version(folder)
    short = clip_id[:8]

    lyrics_rel = entry.get("lyrics") if have_lyrics else None
    if not lyrics_rel and lyrics_text:
        norm = normalize_lyrics(lyrics_text)
        index = existing_lyrics_index(lyrics_dir)
        if norm in index:
            lyrics_rel = f"lyrics/{index[norm]}"
        else:
            fname = f"v{version:02d}--{short}.md"
            (lyrics_dir / fname).write_text(
                build_lyrics_md(title, style, clip, lyrics_text), encoding="utf-8"
            )
            lyrics_rel = f"lyrics/{fname}"

    audio_rel = entry.get("audio") if have_audio else None
    status = "ok"
    if not audio_rel:
        audio_url = clip.get("audio_url") or f"https://cdn1.suno.ai/{clip_id}.mp3"
        m = re.search(r"\.(mp3|m4a|wav|ogg)(?:\?|$)", audio_url)
        ext = f".{m.group(1)}" if m else ".mp3"
        fname = f"v{version:02d}--{short}{ext}"
        if download(ctx, audio_url, audio_dir / fname):
            audio_rel = f"audio/{fname}"
            ensure_id3(ctx, clip, audio_dir / fname)
        else:
            status = "audio_failed"

    meta["clips"][clip_id] = {
        "version": version,
        "title": title,
        "created_at": clip.get("created_at"),
        "model": clip.get("model_name") or clip.get("major_model_version"),
        "style": style,
        "duration": md.get("duration"),
        "audio": audio_rel,
        "lyrics": lyrics_rel,
        "image_url": cover_url(clip),
        "url": f"https://suno.com/song/{clip_id}",
    }
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return status


def main() -> None:
    ap = argparse.ArgumentParser(description="Download your liked songs from Suno")
    ap.add_argument("--headless", action="store_true", help="run without a browser window (after first login)")
    ap.add_argument("--library", default=str(DEFAULT_LIBRARY), help="output directory (default: ./library)")
    ap.add_argument("--profile", default=str(DEFAULT_PROFILE), help="browser profile dir (keeps the session)")
    ap.add_argument("--max", type=int, default=0, help="limit number of clips (0 = all)")
    ap.add_argument("--window", default="1440x900", help="browser window size, WxH (default 1440x900)")
    ap.add_argument("--all", dest="all_songs", action="store_true",
                    help="download all songs from the account, not only liked")
    args = ap.parse_args()

    try:
        win_w, win_h = (int(v) for v in args.window.lower().split("x"))
    except ValueError:
        sys.exit(f"Bad --window value {args.window!r}, expected WxH like 1440x900")

    library = Path(args.library)
    library.mkdir(parents=True, exist_ok=True)
    profile = Path(args.profile)
    profile.mkdir(parents=True, exist_ok=True)

    with Camoufox(
        headless=args.headless,
        persistent_context=True,
        user_data_dir=str(profile),
        humanize=True,
        window=(win_w, win_h),
    ) as ctx:
        page = ctx.new_page()
        catcher = TokenCatcher(page)
        if not ensure_logged_in(page, catcher, args.headless):
            sys.exit(1)

        liked_only = not args.all_songs
        log("Fetching liked songs via API..." if liked_only else "Fetching all songs via API...")
        clips = fetch_liked_via_api(page, catcher, liked_only)
        if clips is None:
            log("API unavailable, falling back to page scroll with response interception...")
            clips = fetch_liked_via_scroll(page, liked_only)

        unique = {c["id"]: c for c in clips}
        clips = sorted(unique.values(), key=lambda c: c.get("created_at") or "")
        if args.max:
            clips = clips[: args.max]
        log(f"Clips found: {len(clips)}")

        ok = skipped = failed = tagged = 0
        for i, clip in enumerate(clips, 1):
            title = clip.get("title") or clip["id"]
            prefix = f"[{i}/{len(clips)}] {title}"
            if (clip.get("status") or "complete") not in ("complete", "streaming"):
                log(f"{prefix}: status '{clip.get('status')}', skipping")
                skipped += 1
                continue
            result = save_clip(ctx, clip, library)
            if result == "skip":
                skipped += 1
                log(f"{prefix}: already downloaded")
            elif result == "tagged":
                tagged += 1
                log(f"{prefix}: cover/tags embedded")
            elif result == "ok":
                ok += 1
                log(f"{prefix}: ✓")
            else:
                failed += 1
                log(f"{prefix}: ⚠ audio download failed (lyrics saved)")

        log(f"\nDone: {ok} new, {tagged} tagged, {skipped} skipped, {failed} failed")
        log(f"Library: {library}")


if __name__ == "__main__":
    main()
