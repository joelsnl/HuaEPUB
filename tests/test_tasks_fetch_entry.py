"""core.tasks._fetch_entry: process isolation, the stall deadline, and Cancel.

Library Update (one novel) goes through core.tasks._fetch_entry, a different path
from the whole-library Check in core/library_check.py. A hung host here must not
freeze the task slot forever, and clicking Cancel must unstick it quickly instead
of leaving the task at "Cancelling..." for the rest of the deadline.

A thread-based deadline (core.utils.run_with_deadline, used elsewhere) still
shares this process's GIL with whatever is stuck — if that stuck call is wedged in
C code that never releases it, nothing else in this process can make progress
either, "abandon the thread" included. _fetch_entry instead runs the actual fetch
in a separate OS process (core.utils.run_isolated_with_deadline / the module-level
_fetch_entry_worker), which this process can kill outright regardless of what it
is doing. These tests mock that boundary (run_isolated_with_deadline itself) to
verify _fetch_entry's own translation of its outcomes, and exercise
_fetch_entry_worker directly (not through a real subprocess — tests stay offline
and fast) to verify its own logic.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from core.download_runner import DownloadCancelled, DownloadControl
from core.library import LibraryEntry
from core.parser import Chapter, NovelInfo
from core.tasks import FETCH_ENTRY_DEADLINE, _fetch_entry, _fetch_entry_worker


@dataclass
class _FakeCache:
    put_calls: list

    def put_chapter_list(self, url, chapters):
        self.put_calls.append((url, chapters))


@dataclass
class _FakeSession:
    control: DownloadControl
    cache: _FakeCache


@dataclass
class _FakeConn:
    """Stands in for the multiprocessing.Connection _fetch_entry_worker sends on."""
    sent: list

    def send(self, value):
        self.sent.append(value)

    def close(self):
        pass


def _entry(url="https://stuck.test/book"):
    return LibraryEntry(source_url=url, title="Book", chapter_count=1, last_chapter_url=f"{url}/c1")


class TestFetchEntryWorker:
    """_fetch_entry_worker runs inside the spawned child; exercised directly here
    (not via a real subprocess) so these tests stay fast and offline."""

    def test_sends_ok_with_info_and_chapters(self, monkeypatch):
        info = NovelInfo(title="T")
        chapters = [Chapter(title="C1", url="https://ok.test/book/c1")]
        monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: object())
        monkeypatch.setattr(
            "core.tasks.fetch_info_and_chapters", lambda parser, url: (info, chapters)
        )

        conn = _FakeConn([])
        _fetch_entry_worker("https://ok.test/book", conn)
        assert conn.sent == [("ok", (info, chapters))]

    def test_sends_error_for_an_unsupported_site(self, monkeypatch):
        monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: None)

        conn = _FakeConn([])
        _fetch_entry_worker("https://nobody-parses-this.test/book", conn)
        assert conn.sent == [("error", "Unsupported site")]

    def test_sends_error_when_the_fetch_raises(self, monkeypatch):
        monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: object())

        def boom(parser, url):
            raise ValueError("bad response")

        monkeypatch.setattr("core.tasks.fetch_info_and_chapters", boom)

        conn = _FakeConn([])
        _fetch_entry_worker("https://stuck.test/book", conn)
        assert conn.sent == [("error", "bad response")]


class TestFetchEntry:
    """_fetch_entry's own translation of run_isolated_with_deadline's outcomes."""

    def test_stuck_fetch_does_not_freeze_the_update_forever(self, monkeypatch):
        def fake_run_isolated(target, args, *, deadline, should_abandon=None, **_kw):
            assert should_abandon is not None and not should_abandon()
            raise TimeoutError("Timed out after 0s (stuck host)")

        monkeypatch.setattr("core.tasks.run_isolated_with_deadline", fake_run_isolated)

        session = _FakeSession(control=DownloadControl(), cache=_FakeCache([]))
        with pytest.raises(Exception) as exc_info:
            _fetch_entry(session, _entry(), require_chapters=True)
        assert not isinstance(exc_info.value, DownloadCancelled)

    def test_cancel_during_a_stuck_fetch_raises_download_cancelled(self, monkeypatch):
        def fake_run_isolated(target, args, *, deadline, should_abandon=None, **_kw):
            assert should_abandon() is True  # _fetch_entry must pass the live flag
            raise TimeoutError("Timed out after 0s (stuck host)")

        monkeypatch.setattr("core.tasks.run_isolated_with_deadline", fake_run_isolated)

        control = DownloadControl()
        control.request_cancel()
        session = _FakeSession(control=control, cache=_FakeCache([]))
        with pytest.raises(DownloadCancelled):
            _fetch_entry(session, _entry(), require_chapters=True)

    def test_normal_fetch_is_unaffected(self, monkeypatch):
        info = NovelInfo(title="T")
        chapters = [Chapter(title="C1", url="https://ok.test/book/c1")]

        def fake_run_isolated(target, args, *, deadline, should_abandon=None, **_kw):
            return (info, chapters)

        monkeypatch.setattr("core.tasks.run_isolated_with_deadline", fake_run_isolated)
        monkeypatch.setattr("core.tasks.get_parser_for_url", lambda _u: object())

        cache = _FakeCache([])
        session = _FakeSession(control=DownloadControl(), cache=cache)
        parser, got_info, got_chapters, new_only = _fetch_entry(
            session, _entry("https://ok.test/book"), require_chapters=True
        )
        assert got_info is info
        assert got_chapters == chapters
        assert cache.put_calls  # TOC snapshot still saved

    def test_fetch_entry_deadline_is_generous(self):
        # Sanity: the real constant should be minutes, not seconds — big enough for a
        # legitimately slow (not stuck) multi-page TOC fetch, plus a fresh process's
        # own startup/import cost, to finish normally.
        assert FETCH_ENTRY_DEADLINE >= 60.0
