"""Download the MTA's static GTFS feeds into the gtfs/ folder.

    uv run python -m app.download_feeds              # every feed, replacing what is there
    uv run python -m app.download_feeds --missing    # only the feeds that are not there yet
    uv run python -m app.download_feeds gtfs_q gtfs_bx

A feed is downloaded and unpacked into a staging folder, checked, and only then swapped in for the
old one. A failed, partial or damaged download therefore never costs you the feed you already have.
The loader (`python -m app.loader`) reads the folders this writes.
"""

from __future__ import annotations

import argparse
import csv
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath

from .settings import DEFAULT_BUS_DIRS, DEFAULT_GTFS_DIR, GTFS_DIR

BASE_URL = "https://rrgtfsfeeds.s3.amazonaws.com"
# The folder names are the settings' own, so this list cannot drift from what the loader reads.
FEED_NAMES: tuple[str, ...] = (DEFAULT_GTFS_DIR.name, *(d.name for d in DEFAULT_BUS_DIRS))
# What the loader needs from every feed. A download without these is not a usable feed.
REQUIRED_FILES = ("routes.txt", "stops.txt", "trips.txt", "stop_times.txt", "shapes.txt")

ATTEMPTS = 3
TIMEOUT_S = 60
EXPIRY_WARNING = timedelta(days=30)
_USER_AGENT = "nyc-transit-feed-downloader"


class FeedError(Exception):
    """A feed could not be downloaded or did not pass the checks. The old feed is untouched."""


def _fetch(url: str, to: Path) -> int:
    """Stream `url` into the file `to`, retrying transient failures. Returns the bytes written."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
            with (
                urllib.request.urlopen(request, timeout=TIMEOUT_S) as response,
                to.open("wb") as out,
            ):
                shutil.copyfileobj(response, out)
            return to.stat().st_size
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == ATTEMPTS:  # a 404 will not get better by waiting
                raise FeedError(f"{url}: HTTP {e.code} {e.reason}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == ATTEMPTS:
                raise FeedError(f"{url}: {getattr(e, 'reason', e)}") from None
        time.sleep(2**attempt)  # 2 s, then 4 s
    raise AssertionError("unreachable")


def _unpack(archive: Path, into: Path) -> None:
    """Extract a feed's zip into `into`, refusing anything that is not a plain GTFS feed."""
    if not zipfile.is_zipfile(archive):
        raise FeedError("the download is not a zip file")
    with zipfile.ZipFile(archive) as zf:
        for member in zf.namelist():
            path = PurePosixPath(member)
            if path.is_absolute() or ".." in path.parts:
                raise FeedError(f"the zip holds a path outside the feed folder: {member!r}")
        if (bad := zf.testzip()) is not None:  # checks every file's CRC
            raise FeedError(f"the zip is damaged ({bad} fails its checksum)")
        zf.extractall(into)
    missing = [name for name in REQUIRED_FILES if not (into / name).is_file()]
    if missing:
        raise FeedError("the zip is not a usable feed, it lacks " + ", ".join(missing))


def _swap_in(staged: Path, final: Path) -> None:
    """Replace `final` with `staged` so that there is never a moment with no feed in place."""
    if not final.exists():
        staged.rename(final)
        return
    old = final.with_name(f"{final.name}.old")
    shutil.rmtree(old, ignore_errors=True)
    final.rename(old)
    try:
        staged.rename(final)
    except OSError:
        old.rename(final)  # put the old feed back
        raise
    shutil.rmtree(old, ignore_errors=True)


def validity(feed_dir: Path) -> tuple[date, date] | None:
    """The first and last day the feed covers, from feed_info.txt, or None if it does not say."""
    try:
        with (feed_dir / "feed_info.txt").open(newline="", encoding="utf-8-sig") as f:
            row = next(csv.DictReader(f))
        parse = lambda s: datetime.strptime(s.strip(), "%Y%m%d").date()  # noqa: E731
        return parse(row["feed_start_date"]), parse(row["feed_end_date"])
    except (OSError, StopIteration, KeyError, ValueError):
        return None


def describe(feed_dir: Path, size: int, today: date) -> str:
    """One line about a freshly installed feed, with a warning if it is out of date soon."""
    text = f"{size / 1e6:.1f} MB"
    window = validity(feed_dir)
    if window is None:
        return f"{text}, no validity dates in feed_info.txt"
    start, end = window
    text += f", valid {start} to {end}"
    if end < today:
        text += " - WARNING: this feed has expired, the MTA has not published a newer one"
    elif end - today <= EXPIRY_WARNING:
        text += f" - warning: expires in {(end - today).days} days"
    return text


def download_feed(name: str, dest: Path, base_url: str = BASE_URL) -> tuple[Path, int]:
    """Download one feed and install it at `dest / name`. Returns the folder and the zip size."""
    dest.mkdir(parents=True, exist_ok=True)
    # Staged beside the final folder so the swap is a rename on one filesystem. The "gtfs_" prefix
    # keeps a leftover from a killed run out of git status.
    work = Path(tempfile.mkdtemp(prefix="gtfs_download_", dir=dest))
    try:
        archive = work / f"{name}.zip"
        size = _fetch(f"{base_url}/{name}.zip", archive)
        staged = work / name
        staged.mkdir()
        _unpack(archive, staged)
        _swap_in(staged, dest / name)
        return dest / name, size
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv: Sequence[str] | None = None, *, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download the MTA GTFS feeds the app loads.")
    parser.add_argument(
        "feeds",
        nargs="*",
        metavar="FEED",
        help=f"feeds to download (default: all of {', '.join(FEED_NAMES)})",
    )
    parser.add_argument(
        "--missing", action="store_true", help="skip feeds that are already in place"
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=GTFS_DIR,
        help="folder to put the feeds in (default: gtfs/ in the repo root)",
    )
    parser.add_argument("--base-url", default=BASE_URL, help=argparse.SUPPRESS)  # for tests
    args = parser.parse_args(argv)
    unknown = [name for name in args.feeds if name not in FEED_NAMES]
    if unknown:
        parser.error(f"unknown feed {', '.join(unknown)}; the feeds are {', '.join(FEED_NAMES)}")

    today = today or date.today()
    failed: list[str] = []
    for name in args.feeds or FEED_NAMES:
        if args.missing and (args.dest / name / "stops.txt").is_file():
            print(f"{name}: already there, skipped")
            continue
        try:
            folder, size = download_feed(name, args.dest, args.base_url)
        except (FeedError, OSError) as e:
            print(f"{name}: FAILED - {e}", file=sys.stderr)
            failed.append(name)
            continue
        print(f"{name}: {describe(folder, size, today)}")

    if failed:
        print(f"\n{len(failed)} of the feeds failed: {', '.join(failed)}", file=sys.stderr)
        print("Feeds that failed were left as they were.", file=sys.stderr)
        return 1
    print("\nDone. Load them into Postgres with: uv run python -m app.loader")
    return 0


if __name__ == "__main__":
    sys.exit(main())
