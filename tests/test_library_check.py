"""Library Check: TOC-only, cached snapshot vs network, per-host delay."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest

from core.cache import NovelCache
from core.download_runner import DownloadCancelled
from core.library import LibraryEntry
from core.library_check import (
    TOC_FRESH_SECONDS,
    HostSessionPool,
    _prefetch_in_process,
    cached_toc_if_fresh,
    chapters_from_toc_rows,
    check_library_entry,
    fetch_toc_chapters,
    host_key,
    run_library_check,
    status_for_chapters,
)
from core.parser import Chapter


@dataclass
class _Rec:
    calls: list
    request_delay: float = 0.0

    def get_chapter_list(self, url):
        self.calls.append(("toc", url))
        n = 3 if url.endswith("a") else 2
        return [Chapter(title=f"C{i}", url=f"{url}/c{i}") for i in range(1, n + 1)]

    def get_novel_info(self, url):
        self.calls.append(("info", url))
        raise AssertionError("Check must not fetch novel info")

    def fetch_all_parallel(self, url):
        self.calls.append(("parallel", url))
        raise AssertionError("Check must not use fetch_all_parallel")


def _entry(url, *, count=2, last=""):
    return LibraryEntry(
        source_url=url,
        title=url.rsplit("/", 1)[-1],
        chapter_count=count,
        last_chapter_url=last or f"{url}/c{count}",
    )


def test_host_key_strips_www():
    assert host_key("https://www.Example.com/book/1") == "example.com"
    assert host_key("https://example.com/book/2") == "example.com"


def test_status_detects_new_chapters():
    entry = _entry("https://a.test/book", count=2, last="https://a.test/book/c2")
    chapters = [
        Chapter("1", "https://a.test/book/c1"),
        Chapter("2", "https://a.test/book/c2"),
        Chapter("3", "https://a.test/book/c3"),
    ]
    st = status_for_chapters(entry, chapters)
    assert st["state"] == "update"
    assert st["new_count"] == 1
    assert st["total"] == 3


def test_cached_toc_if_fresh(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    try:
        cache.put_chapter_list(
            "https://book/1",
            [{"url": "https://book/1/c1", "title": "1"}],
            fetched_at=1_000.0,
        )
        assert cached_toc_if_fresh(
            cache, "https://book/1", now=1_000.0 + 10, max_age=90
        )
        assert cached_toc_if_fresh(
            cache, "https://book/1", now=1_000.0 + 200, max_age=90
        ) is None
    finally:
        cache.close()


def test_check_uses_fresh_toc_without_network(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    pool = HostSessionPool(lambda _u: rec)
    url = "https://a.test/a"
    cache.put_chapter_list(
        url,
        [
            {"url": f"{url}/c1", "title": "1"},
            {"url": f"{url}/c2", "title": "2"},
        ],
        fetched_at=5_000.0,
    )
    entry = _entry(url, count=2, last=f"{url}/c2")
    try:
        st = check_library_entry(
            entry, cache, pool, force=False, now=5_010.0, max_age=90
        )
        assert st["state"] == "current"
        assert st["from_cache"] is True
        assert rec.calls == []
    finally:
        cache.close()


def test_check_refetches_stale_toc_only(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    pool = HostSessionPool(lambda _u: rec)
    url = "https://a.test/a"
    cache.put_chapter_list(
        url,
        [{"url": f"{url}/c1", "title": "1"}],
        fetched_at=1.0,
    )
    entry = _entry(url, count=2, last=f"{url}/c2")
    try:
        st = check_library_entry(
            entry, cache, pool, force=False, now=10_000.0, max_age=90
        )
        assert rec.calls == [("toc", url)]
        assert not any(kind == "info" for kind, _ in rec.calls)
        assert st["state"] == "update"
        assert st["new_count"] == 1
        assert st["from_cache"] is False
        # Fresh snapshot stored for the next Check.
        assert cache.get_chapter_list(url, max_age=TOC_FRESH_SECONDS)
    finally:
        cache.close()


def test_force_ignores_fresh_cache(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    pool = HostSessionPool(lambda _u: rec)
    url = "https://a.test/a"
    cache.put_chapter_list(
        url,
        [{"url": f"{url}/c1", "title": "1"}, {"url": f"{url}/c2", "title": "2"}],
        fetched_at=9_000.0,
    )
    entry = _entry(url, count=2, last=f"{url}/c2")
    try:
        check_library_entry(entry, cache, pool, force=True, now=9_010.0, max_age=90)
        assert rec.calls == [("toc", url)]
    finally:
        cache.close()


def test_fetch_toc_does_not_call_info():
    rec = _Rec([])
    chapters = fetch_toc_chapters(rec, "https://a.test/a")
    assert [c.url for c in chapters] == [
        "https://a.test/a/c1",
        "https://a.test/a/c2",
        "https://a.test/a/c3",
    ]
    assert rec.calls == [("toc", "https://a.test/a")]


def test_same_host_reuses_parser_and_honors_delay(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    sleeps = []
    rec = _Rec([], request_delay=2.0)
    created = []

    def get_parser(url):
        created.append(url)
        return rec

    entries = [
        _entry("https://a.test/a", count=2, last="https://a.test/a/c2"),
        _entry("https://a.test/other", count=2, last="https://a.test/other/c2"),
    ]
    try:
        run_library_check(
            entries,
            cache,
            force=True,
            get_parser=get_parser,
            sleep=sleeps.append,
            clock=lambda: 0.0,
            max_workers=1,
            run_isolated=_prefetch_in_process,
        )
        assert len(created) == 1
        assert rec.calls == [("toc", "https://a.test/a"), ("toc", "https://a.test/other")]
        assert sleeps == [2.0]
    finally:
        cache.close()


def test_run_library_check_reports_updates(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    progress = []
    done = []
    entries = [
        _entry("https://a.test/a", count=2, last="https://a.test/a/c2"),
        _entry("https://b.test/b", count=2, last="https://b.test/b/c2"),
    ]
    try:
        with_updates, total = run_library_check(
            entries,
            cache,
            force=True,
            get_parser=lambda _u: rec,
            on_progress=lambda i, t, n: progress.append((i, t, n)),
            on_entry=lambda u, st: done.append((u, st["state"])),
            max_workers=2,
            run_isolated=_prefetch_in_process,
        )
        assert total == 2
        assert with_updates == 1
        assert len(progress) == 2
        assert progress[0][0] == 1
        states = {u: s for u, s in done}
        assert states["https://a.test/a"] == "update"
        assert states["https://b.test/b"] == "current"
    finally:
        cache.close()


def test_run_library_check_skips_shelved_books(tmp_path):
    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    shelved = _entry("https://b.test/b", count=2, last="https://b.test/b/c2")
    shelved.shelved_at = 1.0
    seen = []
    try:
        _with_updates, total = run_library_check(
            [_entry("https://a.test/a", count=2, last="https://a.test/a/c2"), shelved],
            cache, force=True, get_parser=lambda _u: rec,
            on_entry=lambda u, st: seen.append(u), max_workers=2,
            run_isolated=_prefetch_in_process,
        )
        assert total == 1 and seen == ["https://a.test/a"]
    finally:
        cache.close()


def test_chapters_from_toc_rows():
    ch = chapters_from_toc_rows(
        [{"url": "https://x/1", "title": "One"}, {"url": "", "title": "skip"}]
    )
    assert len(ch) == 1
    assert ch[0].url == "https://x/1"
    assert ch[0].title == "One"


def test_check_paginated_newest_first_stops_at_cursor(tmp_path):
    from bs4 import BeautifulSoup
    from parsers.config import SiteConfigParser

    fetched = []
    spec = {
        "name": "demo.test",
        "domains": ["demo.test"],
        "chapter_list": "ul.toc a",
        "chapter_list_next": "a.next-list",
        "reverse": True,
        "content": ["div.body"],
    }
    parser = SiteConfigParser(spec=spec)
    parser.request_delay = 0
    pages = {
        "https://demo.test/book": (
            "<ul class='toc'>"
            '<a href="/c/5">5</a><a href="/c/4">4</a><a href="/c/3">3</a>'
            "</ul><a class='next-list' href='/book?p=2'>next</a>"
        ),
        "https://demo.test/book?p=2": (
            "<ul class='toc'>"
            '<a href="/c/2">2</a><a href="/c/1">1</a>'
            "</ul>"
        ),
    }

    def fetch_page(url, retries=None):
        fetched.append(url)
        return BeautifulSoup(pages[url], "lxml")

    parser.fetch_page = fetch_page
    cache = NovelCache(tmp_path / "cache.db")
    pool = HostSessionPool(lambda _u: parser)
    entry = LibraryEntry(
        source_url="https://demo.test/book",
        title="t",
        chapter_count=3,
        last_chapter_url="https://demo.test/c/3",
    )
    try:
        st = check_library_entry(entry, cache, pool, force=True)
        assert fetched == ["https://demo.test/book"]
        assert "https://demo.test/book?p=2" not in fetched
        assert st["state"] == "update"
        assert st["new_count"] == 2
        # Partial TOC must not overwrite the reader snapshot.
        assert cache.get_chapter_list("https://demo.test/book") is None

        fetched.clear()
        parser.get_chapter_list("https://demo.test/book")
        assert "https://demo.test/book?p=2" in fetched
    finally:
        cache.close()


def test_check_skips_info_page_when_chapter_list_url(tmp_path):
    from bs4 import BeautifulSoup
    from parsers.config import SiteConfigParser

    fetched = []
    spec = {
        "name": "demo.test",
        "domains": ["demo.test"],
        "visit_toc_first": True,
        "chapter_list_url": "https://demo.test/ajax/{book_id}.html",
        "book_id": "/book/(\\d+)",
        "chapter_list": "ul li a",
        "chapter_href_contains": "/c/",
        "content": ["div.body"],
    }
    parser = SiteConfigParser(spec=spec)
    parser.request_delay = 0
    ajax = (
        "<ul>"
        '<li><a href="/c/1">1</a></li>'
        '<li><a href="/c/2">2</a></li>'
        '<li><a href="/c/3">3</a></li>'
        "</ul>"
    )

    def fetch_html(url, retries=None):
        fetched.append(url)
        return ajax if "ajax" in url else "<html>info</html>"

    def fetch_page(url, retries=None):
        fetched.append(url)
        return BeautifulSoup("<html>info</html>", "lxml")

    parser.fetch_html = fetch_html
    parser.fetch_page = fetch_page
    cache = NovelCache(tmp_path / "cache.db")
    pool = HostSessionPool(lambda _u: parser)
    entry = LibraryEntry(
        source_url="https://demo.test/book/9",
        title="t",
        chapter_count=2,
        last_chapter_url="https://demo.test/c/2",
    )
    try:
        st = check_library_entry(entry, cache, pool, force=True)
        assert st["state"] == "update"
        assert st["new_count"] == 1
        assert fetched == ["https://demo.test/ajax/9.html"]

        fetched.clear()
        parser.get_chapter_list("https://demo.test/book/9")
        assert "https://demo.test/book/9" in fetched
        assert "https://demo.test/ajax/9.html" in fetched
    finally:
        cache.close()


def test_check_oldest_first_pagination_still_walks(tmp_path):
    from bs4 import BeautifulSoup
    from parsers.config import SiteConfigParser

    fetched = []
    spec = {
        "name": "demo.test",
        "domains": ["demo.test"],
        "chapter_list": "ul.toc a",
        "chapter_list_next": "a.next-list",
        "content": ["div.body"],
    }
    parser = SiteConfigParser(spec=spec)
    parser.request_delay = 0
    pages = {
        "https://demo.test/book": (
            "<ul class='toc'>"
            '<a href="/c/1">1</a><a href="/c/2">2</a>'
            "</ul><a class='next-list' href='/book?p=2'>next</a>"
        ),
        "https://demo.test/book?p=2": (
            "<ul class='toc'>"
            '<a href="/c/3">3</a>'
            "</ul>"
        ),
    }

    def fetch_page(url, retries=None):
        fetched.append(url)
        return BeautifulSoup(pages[url], "lxml")

    parser.fetch_page = fetch_page
    cache = NovelCache(tmp_path / "cache.db")
    pool = HostSessionPool(lambda _u: parser)
    entry = LibraryEntry(
        source_url="https://demo.test/book",
        title="t",
        chapter_count=2,
        last_chapter_url="https://demo.test/c/2",
    )
    try:
        st = check_library_entry(entry, cache, pool, force=True)
        assert "https://demo.test/book?p=2" in fetched
        assert st["state"] == "update"
        assert st["new_count"] == 1
    finally:
        cache.close()


def test_check_sets_short_timeout_on_parser(tmp_path):
    from core.library_check import CHECK_RETRIES, CHECK_TIMEOUT

    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    pool = HostSessionPool(lambda _u: rec)
    try:
        check_library_entry(
            _entry("https://a.test/a", count=2, last="https://a.test/a/c2"),
            cache,
            pool,
            force=True,
        )
        assert rec.request_timeout == CHECK_TIMEOUT
        assert rec.fetch_retries == CHECK_RETRIES
        assert rec._check_fetch is True
    finally:
        cache.close()


def test_stuck_host_does_not_block_check_forever(tmp_path):
    """A parser call that never returns (client-side bug bypassing its own HTTP
    timeout, e.g. curl_cffi) must not freeze check_library_entry forever — it
    should give up and report an error instead."""

    never_returns = threading.Event()

    @dataclass
    class _StuckRec:
        request_delay: float = 0.0

        def get_chapter_list(self, url):
            never_returns.wait(5)  # simulate a hung network call
            raise AssertionError("should have been abandoned first")

    cache = NovelCache(tmp_path / "cache.db")
    pool = HostSessionPool(lambda _u: _StuckRec())
    try:
        start = time.monotonic()
        st = check_library_entry(
            _entry("https://stuck.test/a", count=2, last="https://stuck.test/a/c2"),
            cache,
            pool,
            force=True,
            fetch_deadline=0.05,
        )
        elapsed = time.monotonic() - start
        never_returns.set()  # let the leaked worker thread finish, don't leak it past the test
        assert elapsed < 5.0
        assert st["state"] == "error"
        assert "stuck host" in st["error"].lower() or "timed out" in st["error"].lower()
    finally:
        cache.close()


def test_stuck_host_does_not_block_other_hosts(tmp_path):
    """Other hosts' checks must not wait on a host whose fetch is stuck."""

    never_returns = threading.Event()

    @dataclass
    class _StuckRec:
        request_delay: float = 0.0

        def get_chapter_list(self, url):
            never_returns.wait(5)
            raise AssertionError("should have been abandoned first")

    def get_parser(url):
        return _StuckRec() if "stuck" in url else _Rec([])

    cache = NovelCache(tmp_path / "cache.db")
    entries = [
        _entry("https://stuck.test/a", count=2, last="https://stuck.test/a/c2"),
        _entry("https://ok.test/a", count=2, last="https://ok.test/a/c2"),
    ]
    try:
        start = time.monotonic()
        with_updates, total = run_library_check(
            entries,
            cache,
            force=True,
            get_parser=get_parser,
            max_workers=2,
            fetch_deadline=0.05,
            run_isolated=_prefetch_in_process,
        )
        elapsed = time.monotonic() - start
        never_returns.set()
        assert total == 2
        assert elapsed < 5.0  # bounded by fetch_deadline, not stuck forever
    finally:
        cache.close()


def test_cancel_during_a_stuck_check_ends_quickly_as_an_error(tmp_path):
    """Cancel, not the deadline, should unstick a hung Check — same pattern as
    core.tasks._fetch_entry's Cancel-during-Update test."""

    never_returns = threading.Event()

    @dataclass
    class _StuckRec:
        request_delay: float = 0.0

        def get_chapter_list(self, url):
            never_returns.wait(10)
            raise AssertionError("should have been abandoned first")

    cache = NovelCache(tmp_path / "cache.db")
    pool = HostSessionPool(lambda _u: _StuckRec())
    cancelled = threading.Event()

    def cancel_soon():
        time.sleep(0.2)
        cancelled.set()

    canceller = threading.Thread(target=cancel_soon, daemon=True)
    canceller.start()
    try:
        start = time.monotonic()
        st = check_library_entry(
            _entry("https://stuck.test/a", count=2, last="https://stuck.test/a/c2"),
            cache, pool, force=True,
            fetch_deadline=30.0,  # Cancel, not this, must be what ends it
            should_abandon=cancelled.is_set,
        )
        elapsed = time.monotonic() - start
        never_returns.set()
        canceller.join(5)
        assert elapsed < 5.0
        assert st["state"] == "error"
    finally:
        cache.close()


def test_cancel_stops_the_whole_batch_not_just_the_stuck_book(tmp_path):
    """A real bug caught live on the Pi: should_abandon only bounded the one
    stuck fetch inside check_library_entry — Cancel unstuck that book, then
    run_library_check's own loop over the other 166 entries just kept going
    regardless, so the UI sat at "Cancelling..." for the rest of the batch."""
    cache = NovelCache(tmp_path / "cache.db")
    rec = _Rec([])
    cancelled = threading.Event()
    cancelled.set()  # already cancelled before the batch starts
    seen = []
    entries = [
        _entry("https://a.test/a", count=2, last="https://a.test/a/c2"),
        _entry("https://a.test/b", count=2, last="https://a.test/b/c2"),
        _entry("https://a.test/c", count=2, last="https://a.test/c/c2"),
    ]
    try:
        with_updates, total = run_library_check(
            entries, cache, force=True, get_parser=lambda _u: rec,
            on_entry=lambda u, st: seen.append(u), max_workers=1,
            should_abandon=cancelled.is_set, run_isolated=_prefetch_in_process,
        )
        assert total == 3  # reports the library size, not how many were checked
        assert seen == []  # none checked: cancelled before the first one started
    finally:
        cache.close()


def test_cancel_mid_batch_raises_download_cancelled_not_a_timeout(tmp_path):
    """A real bug caught live on the Pi: a Cancel that genuinely worked (the
    batch stopped within seconds) still surfaced as "error: Timed out after
    90s (stuck host)" in the UI, because run_isolated_stream raises the same
    TimeoutError for should_abandon as for a real deadline (by design: see
    its docstring and core.utils.run_with_deadline's). run_library_check
    must tell them apart the same way core.tasks does for single-book
    Update, and raise DownloadCancelled so the task ends as cancelled, not
    errored. run_isolated stands in for run_isolated_stream here (which
    really does raise this way — covered directly in test_utils.py); the
    behavior under test is run_library_check's own translation of it."""
    cache = NovelCache(tmp_path / "cache.db")
    cancelled = threading.Event()  # not set yet: must pass run_group's own pre-check first

    def fake_run_isolated(jobs, get_parser, handle, *, deadline, should_abandon, sleep, clock):
        cancelled.set()  # the batch "noticed" Cancel and is unwinding
        raise TimeoutError("Timed out after 1s (stuck host)")

    try:
        with pytest.raises(DownloadCancelled):
            run_library_check(
                [_entry("https://stuck.test/a", count=2, last="https://stuck.test/a/c2")],
                cache, force=True, get_parser=lambda _u: _Rec([]),
                max_workers=1, should_abandon=cancelled.is_set,
                run_isolated=fake_run_isolated,
            )
    finally:
        cache.close()



def test_run_library_check_batches_one_host_into_a_single_call(tmp_path, monkeypatch):
    """The whole point of prefetch_host_group: one process for a whole host
    group's books, not one per book. Confirmed live to matter on this
    project's reference device (a Raspberry Pi Zero 2 W, 415 MB RAM), where
    spawning a process per book was itself slow enough under memory pressure
    to look exactly like the GIL-starvation bug this exists to prevent."""
    import core.library_check as lc

    calls = []

    def fake_run_isolated_stream(target, args, *, on_message, deadline, poll_interval=1.0, should_abandon=None):
        jobs = args[0]
        calls.append(jobs)
        for url, _until_url, _until_count in jobs:
            on_message(("entry", url, "ok", ([Chapter(title="C1", url=f"{url}/c1")], False)))
        on_message(("done",))

    monkeypatch.setattr(lc, "run_isolated_stream", fake_run_isolated_stream)

    cache = NovelCache(tmp_path / "cache.db")
    entries = [
        _entry("https://a.test/a", count=0, last=""),
        _entry("https://a.test/b", count=0, last=""),
        _entry("https://a.test/c", count=0, last=""),
    ]
    try:
        run_library_check(entries, cache, force=True, max_workers=1)
        assert len(calls) == 1  # one subprocess for all three books, not three
        assert len(calls[0]) == 3
    finally:
        cache.close()


class TestCheckBatchWorker:
    """_check_batch_worker runs inside the spawned child; exercised directly
    here (not via a real subprocess) so these tests stay fast and offline."""

    def test_streams_one_ok_entry_then_done(self, monkeypatch):
        from core.library_check import _check_batch_worker

        rec = _Rec([])
        monkeypatch.setattr("core.library_check.get_parser_for_url", lambda _u: rec)

        sent = []
        conn = type("C", (), {"send": sent.append, "close": lambda self: None})()
        _check_batch_worker([("https://a.test/a", "", 0)], conn)
        assert sent[0][:3] == ("entry", "https://a.test/a", "ok")
        assert sent[-1] == ("done",)

    def test_sends_error_for_an_unsupported_site(self, monkeypatch):
        from core.library_check import _check_batch_worker

        monkeypatch.setattr("core.library_check.get_parser_for_url", lambda _u: None)

        sent = []
        conn = type("C", (), {"send": sent.append, "close": lambda self: None})()
        _check_batch_worker([("https://nobody-parses-this.test/book", "", 0)], conn)
        assert sent == [
            ("entry", "https://nobody-parses-this.test/book", "error", "Unsupported site"),
            ("done",),
        ]

    def test_sets_check_mode_attributes_on_its_own_parser(self, monkeypatch):
        from core.library_check import CHECK_RETRIES, CHECK_TIMEOUT

        rec = _Rec([])
        monkeypatch.setattr("core.library_check.get_parser_for_url", lambda _u: rec)

        conn = type("C", (), {"send": lambda self, v: None, "close": lambda self: None})()
        from core.library_check import _check_batch_worker

        _check_batch_worker([("https://a.test/a", "", 0)], conn)
        assert rec.request_timeout == CHECK_TIMEOUT
        assert rec.fetch_retries == CHECK_RETRIES
        assert rec._check_fetch is True

    def test_one_bad_book_does_not_stop_the_rest_of_the_batch(self, monkeypatch):
        from core.library_check import _check_batch_worker

        def get_parser(url):
            return None if "bad" in url else _Rec([])

        monkeypatch.setattr("core.library_check.get_parser_for_url", get_parser)

        sent = []
        conn = type("C", (), {"send": sent.append, "close": lambda self: None})()
        _check_batch_worker(
            [("https://bad.test/x", "", 0), ("https://a.test/a", "", 0)], conn,
        )
        assert sent[0] == ("entry", "https://bad.test/x", "error", "Unsupported site")
        assert sent[1][:3] == ("entry", "https://a.test/a", "ok")
        assert sent[2] == ("done",)
