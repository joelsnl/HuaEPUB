"""core.tasks._fetch_entry: the stall deadline and Cancel on Library Update.

Library Update (one novel) goes through core.tasks._fetch_entry, a different path
from the whole-library Check in core/library_check.py. It needs the same bound on
a hung info/TOC fetch (core.utils.run_with_deadline) so a bad host can't freeze the
task slot forever, and clicking Cancel must unstick it quickly instead of leaving
the task at "Cancelling..." for the rest of the deadline.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest

from core.download_runner import DownloadCancelled, DownloadControl
from core.library import LibraryEntry
from core.parser import Chapter, NovelInfo
from core.tasks import FETCH_ENTRY_DEADLINE, _fetch_entry


@dataclass
class _FakeCache:
    put_calls: list

    def put_chapter_list(self, url, chapters):
        self.put_calls.append((url, chapters))


@dataclass
class _FakeSession:
    control: DownloadControl
    cache: _FakeCache


def _entry(url="https://stuck.test/book"):
    return LibraryEntry(source_url=url, title="Book", chapter_count=1, last_chapter_url=f"{url}/c1")


class _StuckParser:
    """Looks like a BaseParser whose fetch never returns."""

    def __init__(self, never_returns: threading.Event):
        self._never_returns = never_returns

    def get_novel_info(self, url):
        raise AssertionError("fetch_all_parallel/get_chapter_list should be reached, not this")


def test_stuck_fetch_does_not_freeze_the_update_forever(monkeypatch):
    never_returns = threading.Event()

    def fake_fetch_info_and_chapters(parser, url):
        never_returns.wait(5)  # simulate a hung network call (client-side timeout bug)
        raise AssertionError("should have been abandoned first")

    monkeypatch.setattr("core.tasks.fetch_info_and_chapters", fake_fetch_info_and_chapters)
    monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: object())
    monkeypatch.setattr("core.tasks.FETCH_ENTRY_DEADLINE", 0.05)

    session = _FakeSession(control=DownloadControl(), cache=_FakeCache([]))
    start = time.monotonic()
    with pytest.raises(Exception) as exc_info:
        _fetch_entry(session, _entry(), require_chapters=True)
    elapsed = time.monotonic() - start
    never_returns.set()  # let the leaked worker thread finish, don't leak it past the test
    assert elapsed < 5.0
    assert not isinstance(exc_info.value, DownloadCancelled)


def test_cancel_during_a_stuck_fetch_ends_quickly_as_cancelled(monkeypatch):
    never_returns = threading.Event()

    def fake_fetch_info_and_chapters(parser, url):
        never_returns.wait(10)
        raise AssertionError("should have been abandoned first")

    monkeypatch.setattr("core.tasks.fetch_info_and_chapters", fake_fetch_info_and_chapters)
    monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: object())
    # A long deadline: Cancel, not the deadline, must be what ends this quickly.
    monkeypatch.setattr("core.tasks.FETCH_ENTRY_DEADLINE", 30.0)

    control = DownloadControl()
    session = _FakeSession(control=control, cache=_FakeCache([]))

    def cancel_soon():
        time.sleep(0.2)
        control.request_cancel()

    canceller = threading.Thread(target=cancel_soon, daemon=True)
    canceller.start()

    start = time.monotonic()
    with pytest.raises(DownloadCancelled):
        _fetch_entry(session, _entry(), require_chapters=True)
    elapsed = time.monotonic() - start
    never_returns.set()
    canceller.join(5)
    assert elapsed < 5.0  # ended on Cancel, nowhere near the 30s deadline


def test_normal_fetch_is_unaffected(monkeypatch):
    info = NovelInfo(title="T")
    chapters = [Chapter(title="C1", url="https://ok.test/book/c1")]

    monkeypatch.setattr(
        "core.tasks.fetch_info_and_chapters", lambda parser, url: (info, chapters)
    )
    monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: object())

    cache = _FakeCache([])
    session = _FakeSession(control=DownloadControl(), cache=cache)
    parser, got_info, got_chapters, new_only = _fetch_entry(
        session, _entry("https://ok.test/book"), require_chapters=True
    )
    assert got_info is info
    assert got_chapters == chapters
    assert cache.put_calls  # TOC snapshot still saved


def test_fetch_entry_deadline_is_generous():
    # Sanity: the real constant should be minutes, not seconds — big enough for a
    # legitimately slow (not stuck) multi-page TOC fetch to finish normally.
    assert FETCH_ENTRY_DEADLINE >= 60.0
