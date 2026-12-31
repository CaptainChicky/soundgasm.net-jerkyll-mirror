"""
Audiochan handler, uses gallery-dl for metadata extraction and downloads.

Audiochan now puts a human-verification check in front of its stream URLs, so
gallery-dl needs cookies from a browser session that already passed it.
Cookie sources are tried in this order: Firefox, Chrome, then no cookies at
all (some tracks aren't gated). If every attempt fails, a diagnostic is printed.

Before running: open the track in your browser, pass the verification if it
asks, and let the track play for a second.

Requirements: gallery-dl on PATH  (pip install gallery-dl)

Optional environment variables:
  AUDIOCHAN_BROWSERS  comma-separated browser order (default "firefox,chrome")
  AUDIOCHAN_UA        your browser's User-Agent string, sent with every request
"""
import glob
import json
import os
import shutil
import subprocess

from ..config import resolve_author, log_ok, log_warn, log_error
from ..registry import audio_metadata, register
from ..yaml_store import is_already_archived

BROWSERS = [
    b.strip()
    for b in os.environ.get("AUDIOCHAN_BROWSERS", "firefox,chrome").split(",")
    if b.strip()
]
USER_AGENT = os.environ.get("AUDIOCHAN_UA")


# == gallery-dl runner with cookie fallback ===========================

def _gdl_cmd(args, browser):
    """Build a gallery-dl command line. browser=None means no cookies."""
    cmd = ["gallery-dl"]
    if browser:
        cmd += ["--cookies-from-browser", browser]
    if USER_AGENT:
        cmd += ["--user-agent", USER_AGENT]
    return cmd + list(args)


def _run_gdl(args, browsers):
    """
    Run gallery-dl once per entry in `browsers` until one succeeds.
    A None entry means "no cookies".

    Returns (CompletedProcess, browser_used), or (None, None) after printing
    a diagnostic if every attempt failed.
    """
    failures = []
    for browser in browsers:
        label = browser or "no cookies"
        print(f"  Trying gallery-dl with {label}...")
        proc = subprocess.run(
            _gdl_cmd(args, browser),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if proc.returncode == 0:
            if failures:
                log_ok(f"Worked with {label}.")
            return proc, browser
        failures.append((label, proc.stderr.strip()))
        log_warn(f"Failed with {label}.")

    _print_diagnostics(failures)
    return None, None


def _print_diagnostics(failures):
    log_error("gallery-dl failed. Tried: " + ", ".join(l for l, _ in failures))
    for label, err in failures:
        last = err.splitlines()[-1] if err else "(no error output)"
        print(f"    {label}: {last}")
    print()

    if any("403 Forbidden" in err for _, err in failures):
        print("  A 403 here usually means audiochan's playback verification.")
        print("  What to try:")
        print("    1. Open this track in Firefox, pass the verification if it")
        print("       asks, press play, then run the script again.")
        print("    2. Cookies alone may not be enough. Set your browser's")
        print("       User-Agent (search 'what is my user agent' in that browser):")
        print('         PowerShell:  $env:AUDIOCHAN_UA = "Mozilla/5.0 ..."')
        print("         cmd:         set AUDIOCHAN_UA=Mozilla/5.0 ...")
        print("    3. Chrome/Edge cookies can be unreadable on recent Windows.")
        print("       Firefox is the most reliable source.")
        print("    4. Last resort: download the track manually in your browser.")
    else:
        print("  This doesn't look like the verification check. Read the errors")
        print("  above (wrong URL? track removed? gallery-dl missing a dependency?).")


def _find_downloaded(media_dir, slug):
    """
    Find the downloaded file for `slug` with ANY extension.

    gallery-dl corrects the extension from the real file contents, so the API
    can say ".wav" while the file on disk ends up as ".mp4". Returns the
    newest match (ignoring unfinished .part files) or None.
    """
    pattern = os.path.join(glob.escape(media_dir), glob.escape(slug) + ".*")
    matches = [m for m in glob.glob(pattern) if not m.endswith(".part")]
    return max(matches, key=os.path.getmtime) if matches else None


# == Handler ==========================================================

def get_metadata_audiochan(url):
    if shutil.which("gallery-dl") is None:
        log_error("gallery-dl not found on PATH.")
        print("  Install it:  pip install gallery-dl  (or grab the binary)")
        return

    # == Metadata via gallery-dl JSON dump =========================
    # (-j still requests the stream URL, so it needs the cookies too.)
    print("  Fetching metadata via gallery-dl...")
    result, browser = _run_gdl(["-j", url], BROWSERS + [None])
    if result is None:
        return

    try:
        entries = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        log_error(f"Could not parse gallery-dl JSON output: {e}")
        print(f"  Raw output:\n{result.stdout[:500]}")
        return

    # Find the best metadata entry (type-3 preferred, type-2 fallback)
    info = None
    for entry in entries:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        if entry[0] == 3 and len(entry) >= 3:
            info = entry[2]
            break
        elif entry[0] == 2 and info is None:
            info = entry[1]

    if info is None:
        log_error("Could not extract metadata from gallery-dl output.")
        print(f"  Raw output:\n{result.stdout[:500]}")
        return

    # == Parse fields ==============================================
    user_obj = info.get("user") or {}
    username = user_obj.get("username") or user_obj.get("display_name") or "unknown_audiochan_user"
    username = resolve_author(username)

    if username == "unknown_audiochan_user":
        log_error("Username not found, falling back to 'unknown_audiochan_user'")
    else:
        log_ok(f"Username: {username}")

    title = info.get("title") or "No title found"
    if title == "No title found":
        log_warn(f"Title not found for {url}")
    else:
        log_ok(f"Title: {title}")

    desc_raw = info.get("description")
    if isinstance(desc_raw, list):
        description = "\n".join(desc_raw)
    elif isinstance(desc_raw, str):
        description = desc_raw
    else:
        description = "No description found"

    if description == "No description found":
        log_warn(f"Description not found for {url}")
    else:
        log_ok(f"Description: {description[:80]}...")

    listen_count = info.get("valid_listens")
    if listen_count is not None:
        playcount = str(listen_count)
        log_ok(f"Playcount: {playcount}")
    else:
        playcount = "No playcount found"
        log_warn(f"Playcount not found for {url}")
        related = {
            k: v for k, v in info.items()
            if isinstance(v, (int, float, str))
            and any(w in k.lower() for w in ("listen", "play", "count", "view"))
        }
        if related:
            print(f"  Possibly related fields in the metadata: {related}")
        else:
            print("  No listen/play/count/view fields in the metadata at all.")

    slug = info.get("slug") or str(info.get("id", "unknown"))
    ext = info.get("extension") or "mp3"
    audio_filename = f"{slug}.{ext}"
    log_ok(f"Audio filename: {audio_filename}")

    # == Download ==================================================
    media_dir = f"./media/{username}"

    # The real file may have a different extension than the API reported
    # (e.g. API says .wav, gallery-dl saves .mp4), so look by slug instead.
    existing = _find_downloaded(media_dir, slug)
    if existing:
        audio_filename = os.path.basename(existing)

    if is_already_archived(username, audio_filename):
        log_ok(f"Already archived for {username}. Skipping download.")
        return

    if existing:
        output_path = existing
        log_ok(f"File already on disk: {output_path}. Skipping download.")
    else:
        os.makedirs(media_dir, exist_ok=True)

        # Reuse whichever cookie source worked for the metadata call.
        print(f"  Downloading audio to {media_dir}...")
        dl, _ = _run_gdl(
            [
                "-d", ".",
                "-o", f"directory={json.dumps(['media', username])}",
                "-o", f"filename={slug}.{{extension}}",
                url,
            ],
            [browser],
        )
        if dl is None:
            return

        output_path = _find_downloaded(media_dir, slug)

        # Hunt for the file if gallery-dl ignored our output overrides
        if output_path is None:
            default_dir = os.path.join(".", "gallery-dl", "audiochan", username)
            candidates = glob.glob(os.path.join(glob.escape(default_dir), "*"))
            if candidates:
                actual = max(candidates, key=os.path.getmtime)
                output_path = os.path.join(media_dir, os.path.basename(actual))
                shutil.move(actual, output_path)
                log_ok(f"Moved {actual} -> {output_path}")
            else:
                log_error("Could not locate downloaded file.")
                print(f"  gallery-dl stdout:\n{dl.stdout}")
                return

        audio_filename = os.path.basename(output_path)
        log_ok(f"Downloaded: {output_path}")

    audio_metadata.append([username, title, description, playcount, audio_filename])


register("audiochan", "audiochan", get_metadata_audiochan)