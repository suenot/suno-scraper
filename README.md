# suno-scraper

Download your **liked** songs from [Suno](https://suno.com) — both audio and
lyrics — organized one folder per song, with versioned files.

Built on [Camoufox](https://github.com/daijro/camoufox) (anti-detect Firefox)
with a persistent browser profile: log in once, then run headless.

## Why

Suno has no "export my likes" button. If you mark your best generations with
a like, this tool turns them into a local, versioned library:

```
library/
  my-song/
    lyrics/
      v01.md              # a lyric version
      v02--a1b2c3d4.md    # another lyric version (suffix = Suno clip id)
    audio/
      v01--9f8e7d6c.mp3   # audio versions
      v02--a1b2c3d4.mp3
    meta.json             # Suno clip id -> files, style, model, date, URL
```

Multiple generations of the same song (same title) land in the same folder
as new versions. Identical lyrics are deduplicated — `meta.json` just points
to the existing file.

## Install

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m camoufox fetch        # downloads the Camoufox browser
```

Python 3.11/3.12 recommended. Playwright is pinned to `<1.50` — newer
versions are [incompatible](https://github.com/daijro/camoufox/discussions/230)
with Camoufox's Firefox build.

## Usage

First run — a browser window opens, log in to suno.com (Google/Discord/email).
The session is saved to `.profile/` (gitignored), so this is needed only once:

```bash
python suno_scraper.py
```

All subsequent runs:

```bash
python suno_scraper.py --headless
```

The script is idempotent: already downloaded clips are skipped, so re-run it
whenever you like new songs.

| Flag | Description |
|---|---|
| `--headless` | no browser window (after the first login) |
| `--library DIR` | output directory (default `./library`) |
| `--profile DIR` | browser profile dir (default `.profile/` next to the script) |
| `--max N` | process only N clips (useful for a test run) |
| `--window WxH` | browser window size (default `1440x900`) |
| `--all` | download all songs from the account, not only liked |

## How it works

1. Camoufox opens suno.com with a persistent profile.
2. The Clerk session JWT is captured from the site's own API requests
   (Suno no longer exposes `window.Clerk`), refreshed automatically as it
   expires.
3. Liked clips are listed via Suno's internal API
   (`/api/feed/v2?is_liked=true`), called from the page context.
4. If the API changes, a fallback kicks in: scroll the likes page and
   intercept feed responses.
5. Audio is downloaded from the CDN; lyrics are saved as markdown with
   title, style and a link back to the Suno clip.
6. The generated cover art, title and artist are embedded into the mp3 as
   ID3 tags (the CDN serves bare files). Re-running backfills tags into
   previously downloaded files too.

Song folders are matched by a slug of the title (unicode-aware, accents
stripped), so "MY SONG!" and "My Song" end up in the same folder.

## Disclaimer

For personal backup of your own account's content. Not affiliated with Suno.
