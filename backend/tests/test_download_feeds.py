"""The feed downloader, run offline against zips served from a temporary folder (file:// URLs)."""

from __future__ import annotations

import urllib.error
import zipfile
from datetime import date
from pathlib import Path

import pytest

from app import download_feeds as dl


def make_zip(
    path: Path,
    *,
    marker: str = "new",
    end: str = "20271231",
    omit: str | None = None,
    extra: dict[str, str] | None = None,
) -> None:
    """A tiny feed zip: the required files, a marker to tell versions apart, and feed_info.txt."""
    files = {name: f"{marker}\n" for name in dl.REQUIRED_FILES if name != omit}
    files["feed_info.txt"] = (
        f"feed_publisher_name,feed_start_date,feed_end_date\nMTA,20260101,{end}\n"
    )
    files.update(extra or {})
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Retries pause for seconds, which no test here should wait for."""
    monkeypatch.setattr(dl.time, "sleep", lambda _: None)


@pytest.fixture
def remote(tmp_path) -> Path:
    """A folder standing in for the MTA's server, with a good zip for every feed."""
    server = tmp_path / "server"
    server.mkdir()
    for name in dl.FEED_NAMES:
        make_zip(server / f"{name}.zip")
    return server


@pytest.fixture
def dest(tmp_path) -> Path:
    return tmp_path / "repo"


def run(remote: Path, dest: Path, *args: str, today: date = date(2026, 11, 18)) -> int:
    return dl.main([*args, "--dest", str(dest), "--base-url", remote.as_uri()], today=today)


def test_feed_names_are_the_folders_the_loader_reads():
    assert dl.FEED_NAMES == (
        "gtfs_subway", "gtfs_bx", "gtfs_b", "gtfs_m", "gtfs_q", "gtfs_si", "gtfs_busco",
    )  # fmt: skip


def test_downloads_every_feed_and_leaves_nothing_behind(remote, dest, capsys):
    assert run(remote, dest) == 0
    for name in dl.FEED_NAMES:
        assert all((dest / name / f).is_file() for f in dl.REQUIRED_FILES), name
        assert (dest / name / "feed_info.txt").is_file()
    assert sorted(p.name for p in dest.iterdir()) == sorted(dl.FEED_NAMES)  # no staging folders
    out = capsys.readouterr().out
    assert "gtfs_subway:" in out and "valid 2026-01-01 to 2027-12-31" in out
    assert "app.loader" in out  # says what to do next


def test_replaces_an_existing_feed_completely(remote, dest):
    old = dest / "gtfs_q"
    old.mkdir(parents=True)
    (old / "stops.txt").write_text("old\n")
    (old / "leftover.txt").write_text("a file the new feed does not have\n")
    assert run(remote, dest, "gtfs_q") == 0
    assert (dest / "gtfs_q" / "stops.txt").read_text() == "new\n"
    assert not (dest / "gtfs_q" / "leftover.txt").exists()
    assert not (dest / "gtfs_q.old").exists()


def test_only_the_feeds_named_are_downloaded(remote, dest):
    assert run(remote, dest, "gtfs_q", "gtfs_si") == 0
    assert sorted(p.name for p in dest.iterdir()) == ["gtfs_q", "gtfs_si"]


def test_missing_flag_skips_feeds_already_in_place(remote, dest, capsys):
    have = dest / "gtfs_b"
    have.mkdir(parents=True)
    (have / "stops.txt").write_text("mine\n")
    assert run(remote, dest, "--missing") == 0
    assert (have / "stops.txt").read_text() == "mine\n"  # untouched
    assert (dest / "gtfs_q" / "stops.txt").read_text() == "new\n"  # the rest were fetched
    assert "gtfs_b: already there, skipped" in capsys.readouterr().out


def test_an_unknown_feed_name_is_refused(remote, dest, capsys):
    with pytest.raises(SystemExit) as e:
        run(remote, dest, "gtfs_nope")
    assert e.value.code == 2
    assert "unknown feed gtfs_nope" in capsys.readouterr().err
    assert not dest.exists()


def _keeps_old_feed(dest: Path, name: str = "gtfs_q") -> Path:
    old = dest / name
    old.mkdir(parents=True)
    (old / "stops.txt").write_text("old\n")
    return old


def test_a_failed_download_keeps_the_old_feed_and_the_others_still_install(remote, dest, capsys):
    old = _keeps_old_feed(dest)
    (remote / "gtfs_q.zip").unlink()  # the server has no such file
    assert run(remote, dest) == 1
    assert (old / "stops.txt").read_text() == "old\n"
    assert (dest / "gtfs_bx" / "stops.txt").read_text() == "new\n"  # one failure stops nothing else
    err = capsys.readouterr().err
    assert "gtfs_q: FAILED" in err and "left as they were" in err
    assert sorted(p.name for p in dest.iterdir()) == sorted(dl.FEED_NAMES)  # no staging folders


@pytest.mark.parametrize(
    ("what", "message"),
    [
        ("not a zip", "not a zip file"),
        ("no stop_times", "lacks stop_times.txt"),
        ("path outside", "outside the feed folder"),
    ],
)
def test_a_bad_zip_is_refused_and_the_old_feed_survives(remote, dest, capsys, what, message):
    old = _keeps_old_feed(dest)
    bad = remote / "gtfs_q.zip"
    if what == "not a zip":
        bad.write_text("<html>Access denied</html>")
    elif what == "no stop_times":
        make_zip(bad, omit="stop_times.txt")
    else:
        make_zip(bad, extra={"../../escaped.txt": "x"})
    assert run(remote, dest, "gtfs_q") == 1
    assert message in capsys.readouterr().err
    assert (old / "stops.txt").read_text() == "old\n"
    assert not (dest.parent / "escaped.txt").exists()
    assert sorted(p.name for p in dest.iterdir()) == ["gtfs_q"]


def test_a_damaged_zip_is_refused(remote, dest, capsys):
    path = remote / "gtfs_q.zip"
    make_zip(path)
    data = bytearray(path.read_bytes())
    data[40] ^= 0xFF  # flip a byte inside the first file's data
    path.write_bytes(bytes(data))
    assert run(remote, dest, "gtfs_q") == 1
    assert "damaged" in capsys.readouterr().err
    assert not (dest / "gtfs_q").exists()


@pytest.mark.parametrize(
    ("end", "expect"),
    [
        ("20261101", "WARNING: this feed has expired"),
        ("20261210", "warning: expires in 22 days"),
        ("20270601", None),
    ],
)
def test_warns_about_a_feed_that_has_expired_or_soon_will(remote, dest, capsys, end, expect):
    make_zip(remote / "gtfs_q.zip", end=end)
    assert run(remote, dest, "gtfs_q") == 0  # a stale feed is still installed, it is only reported
    line = capsys.readouterr().out.splitlines()[0]
    if expect:
        assert expect in line
    else:
        assert "warn" not in line.lower()


def test_a_feed_without_validity_dates_is_still_installed(remote, dest, capsys):
    path = remote / "gtfs_q.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name in dl.REQUIRED_FILES:
            zf.writestr(name, "x\n")
    assert run(remote, dest, "gtfs_q") == 0
    assert "no validity dates" in capsys.readouterr().out


def test_validity_reads_a_feed_info_with_a_byte_order_mark(tmp_path):
    (tmp_path / "feed_info.txt").write_bytes(
        "﻿feed_start_date,feed_end_date\n20260101,20261231\n".encode()
    )
    assert dl.validity(tmp_path) == (date(2026, 1, 1), date(2026, 12, 31))
    assert dl.validity(tmp_path / "nowhere") is None


def test_transient_failures_are_retried_and_permanent_ones_are_not(monkeypatch, remote, dest):
    real = urllib.request.urlopen
    sleeps: list[float] = []
    monkeypatch.setattr(dl.time, "sleep", sleeps.append)

    def flaky(error: Exception, fails: int):
        calls = {"n": 0}

        def fake(request, timeout):
            calls["n"] += 1
            if calls["n"] <= fails:
                raise error
            return real(request, timeout=timeout)

        monkeypatch.setattr(dl.urllib.request, "urlopen", fake)
        return calls

    server_error = urllib.error.HTTPError("u", 503, "Service Unavailable", {}, None)  # type: ignore[arg-type]
    calls = flaky(server_error, fails=2)
    assert run(remote, dest, "gtfs_q") == 0
    assert calls["n"] == 3 and sleeps == [2, 4]  # two retries, with a growing pause

    sleeps.clear()
    not_found = urllib.error.HTTPError("u", 404, "Not Found", {}, None)  # type: ignore[arg-type]
    calls = flaky(not_found, fails=99)
    assert run(remote, dest, "gtfs_si") == 1
    assert calls["n"] == 1 and sleeps == []  # a 404 is not retried

    calls = flaky(urllib.error.URLError("connection reset"), fails=99)
    assert run(remote, dest, "gtfs_m") == 1
    assert calls["n"] == dl.ATTEMPTS  # a network error is retried, then given up on
