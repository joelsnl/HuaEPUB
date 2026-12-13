"""Tests for core.cache.NovelCache (uses a temp database)."""

import threading
import time

import pytest

from core.cache import NovelCache


def _wait_until_not_vacuuming(cache, timeout=5.0):
    """Reads return a miss while a background VACUUM runs (see core/cache.py's
    is_vacuuming/_lock_unless_vacuuming), so a caller that wants a read to reflect
    the state after an eviction must wait for the VACUUM to finish first."""
    deadline = time.monotonic() + timeout
    while cache.is_vacuuming() and time.monotonic() < deadline:
        time.sleep(0.01)


@pytest.fixture
def cache(tmp_path):
    c = NovelCache(tmp_path / 'cache.db')
    yield c
    c.close()


class TestChapterCache:
    def test_roundtrip(self, cache):
        cache.put_chapter('book1', 'https://x/1', '第1章', '<p>content</p>')
        assert cache.get_chapter('https://x/1') == '<p>content</p>'

    def test_miss_returns_none(self, cache):
        assert cache.get_chapter('https://x/nope') is None

    def test_empty_content_not_stored(self, cache):
        cache.put_chapter('book1', 'https://x/1', 't', '')
        assert cache.get_chapter('https://x/1') is None

    def test_count_and_clear_book(self, cache):
        cache.put_chapter('book1', 'https://x/1', 't1', 'c1')
        cache.put_chapter('book1', 'https://x/2', 't2', 'c2')
        cache.put_chapter('book2', 'https://y/1', 't', 'c')
        assert cache.count_chapters('book1') == 2
        cache.clear_book('book1')
        assert cache.count_chapters('book1') == 0
        assert cache.get_chapter('https://y/1') == 'c'

    def test_count_cached_urls(self, cache):
        cache.put_chapter('book1', 'https://x/1', 't1', 'c1')
        cache.put_chapter('book1', 'https://x/2', 't2', 'c2')
        assert cache.count_cached_urls(['https://x/1', 'https://x/2', 'https://x/missing']) == 2
        assert cache.count_cached_urls([]) == 0

    def test_overwrite(self, cache):
        cache.put_chapter('b', 'https://x/1', 't', 'old')
        cache.put_chapter('b', 'https://x/1', 't', 'new')
        assert cache.get_chapter('https://x/1') == 'new'

    def test_sample_chapter_contents_first_and_last(self, cache):
        for i in range(6):
            cache.put_chapter("book1", f"https://x/{i}", f"t{i}", f"chapter-{i}-html")
        sample = cache.sample_chapter_contents("book1", limit=4)
        assert "chapter-0-html" in sample
        assert "chapter-5-html" in sample
        assert len(sample) <= 4


class TestTranslationCache:
    def test_roundtrip(self, cache):
        cache.put_translation('你好', 'Hello', 'google')
        assert cache.get_translation('你好', 'google') == 'Hello'

    def test_backend_isolation(self, cache):
        cache.put_translation('你好', 'Hello (google)', 'google')
        assert cache.get_translation('你好', 'libretranslate') is None

    def test_delete(self, cache):
        cache.put_translation('你好', 'Hello', 'google')
        cache.delete_translation('你好', 'google')
        assert cache.get_translation('你好', 'google') is None

    def test_whitespace_normalized_key(self, cache):
        cache.put_translation('  你好  ', 'Hello', 'google')
        assert cache.get_translation('你好', 'google') == 'Hello'

    def test_internal_whitespace_normalized(self, cache):
        cache.put_translation('你好\n世界', 'Hello world', 'google')
        assert cache.get_translation('你好 世界', 'google') == 'Hello world'

    def test_bulk_get_and_delete(self, cache):
        cache.put_translation('甲', 'A', 'google')
        cache.put_translation('乙', 'B', 'google')
        cache.put_translation('丙', 'C', 'libretranslate')
        hits = cache.get_translations_bulk(['甲', '乙', '丁'], ['google'])
        assert hits['甲'] == 'A'
        assert hits['乙'] == 'B'
        assert '丁' not in hits
        cache.delete_translations([('甲', 'google'), ('乙', 'google')])
        assert cache.get_translation('甲', 'google') is None
        assert cache.get_translation('丙', 'libretranslate') == 'C'

    def test_chapter_fingerprint_roundtrip(self, cache):
        from core.cache import chapter_fingerprint

        html = '<p>这是一段中文</p>'
        fp = chapter_fingerprint(html)
        cache.put_chapter_translation(fp, 'google', ['Hello'], commit=True)
        assert cache.get_chapter_translation(fp, 'google') == ['Hello']
        assert cache.get_chapter_translation('nope', 'google') is None
        cache.delete_chapter_translation(fp, 'google')
        assert cache.get_chapter_translation(fp, 'google') is None


class TestCoverCache:
    def test_roundtrip(self, cache):
        cache.put_cover(b"\xff\xd8fake", cover_url="https://x/cover.jpg", content_type="image/jpeg")
        assert cache.get_cover(cover_url="https://x/cover.jpg") == b"\xff\xd8fake"

    def test_source_url_fallback_key(self, cache):
        cache.put_cover(b"img", source_url="https://book/1")
        assert cache.get_cover(source_url="https://book/1") == b"img"
        assert cache.get_cover(cover_url="https://other") is None

    def test_empty_not_stored(self, cache):
        cache.put_cover(b"", cover_url="https://x/c.jpg")
        assert cache.get_cover(cover_url="https://x/c.jpg") is None


class TestChapterListCache:
    def test_roundtrip_dicts(self, cache):
        cache.put_chapter_list("https://book/1", [
            {"url": "https://book/1/c1", "title": "Ch1"},
            {"url": "https://book/1/c2", "title": "Ch2"},
        ])
        got = cache.get_chapter_list("https://book/1")
        assert got == [
            {"url": "https://book/1/c1", "title": "Ch1"},
            {"url": "https://book/1/c2", "title": "Ch2"},
        ]

    def test_purge_book_drops_chapters_cover_and_toc(self, cache):
        cache.put_chapter("https://book/1", "https://book/1/c1", "t", "c")
        cache.put_cover(b"img", source_url="https://book/1")
        cache.put_cover(b"jpg", cover_url="https://book/1/cover.jpg")
        cache.put_chapter_list("https://book/1", [{"url": "https://book/1/c1", "title": "t"}])
        cache.put_chapter("https://other", "https://other/c1", "t", "keep")
        cache.purge_book("https://book/1", cover_url="https://book/1/cover.jpg")
        assert cache.count_chapters("https://book/1") == 0
        assert cache.get_chapter("https://other/c1") == "keep"
        assert cache.get_cover(source_url="https://book/1") is None
        assert cache.get_cover(cover_url="https://book/1/cover.jpg") is None
        assert cache.get_chapter_list("https://book/1") is None

    def test_meta_includes_fetched_at(self, cache):
        cache.put_chapter_list(
            "https://book/1",
            [{"url": "https://book/1/c1", "title": "Ch1"}],
            fetched_at=1_700_000_000,
        )
        meta = cache.get_chapter_list_meta("https://book/1")
        assert meta is not None
        rows, fetched_at = meta
        assert rows[0]["url"] == "https://book/1/c1"
        assert fetched_at == 1_700_000_000

    def test_max_age_skips_stale_toc(self, cache):
        cache.put_chapter_list(
            "https://book/1",
            [{"url": "https://book/1/c1", "title": "Ch1"}],
            fetched_at=1_000.0,
        )
        assert cache.get_chapter_list("https://book/1") is not None
        assert cache.get_chapter_list("https://book/1", max_age=10) is None

    def test_english_titles_survive_toc_refresh_and_purge(self, cache):
        from core.cache import english_chapter_title, remember_english_chapter_titles
        from core.parser import Chapter

        assert english_chapter_title("Chapter 1 Talent Stripped") == "Chapter 1 Talent Stripped"
        assert english_chapter_title("第1章 天赋") == ""
        assert english_chapter_title("Chapter 12") == ""
        url = "https://book/1"
        remember_english_chapter_titles(cache, url, [
            Chapter(title="Chapter 1 Talent Stripped", url=f"{url}/1"),
            Chapter(title="第2章", url=f"{url}/2"),
        ])
        got = cache.get_english_chapter_titles(url)
        assert got[0] == {"url": f"{url}/1", "title": "Chapter 1 Talent Stripped"}
        assert got[1]["title"] == ""
        cache.put_chapter_list(url, [{"url": f"{url}/1", "title": "第1章"}])
        assert cache.get_chapter_list(url)[0]["title"] == "第1章"
        assert cache.get_english_chapter_titles(url)[0]["title"] == "Chapter 1 Talent Stripped"
        cache.purge_book(url)
        assert cache.get_english_chapter_titles(url) is None


class TestCacheEviction:
    def test_evicts_oldest_chapters_when_over_cap(self, tmp_path):
        path = tmp_path / "cache.db"
        cache = NovelCache(path, max_bytes=0)
        blob = "x" * 50_000
        for i in range(8):
            cache.put_chapter("b", f"https://x/{i}", f"t{i}", blob)
        assert cache.get_chapter("https://x/0") == blob
        # Keep about three 50 KB chapters plus SQLite overhead.
        cache._max_bytes_override = 250_000
        removed = cache.maybe_evict()
        assert removed >= 1
        # Eviction kicks off a background VACUUM (see test_eviction_defers_vacuum_to_a_
        # background_thread); reads are non-blocking during it (see
        # test_cache_vacuum_nonblocking.py), so wait it out before asserting on reads.
        _wait_until_not_vacuuming(cache)
        assert cache.get_chapter("https://x/0") is None
        assert cache.get_chapter("https://x/7") == blob
        cache.close()

    def test_eviction_defers_vacuum_to_a_background_thread(self, tmp_path):
        """Caught live on a Raspberry Pi: VACUUM on a large cache.db near the
        cap can take minutes on slow disk, and it used to run inline inside
        maybe_evict(), on whatever thread (a Check or download loop) called
        it — freezing that loop, and anything waiting on it to notice
        Cancel, for the whole time. maybe_evict() must return once eviction
        itself (fast) is done, without waiting for VACUUM."""
        path = tmp_path / "cache.db"
        cache = NovelCache(path, max_bytes=0)
        blob = "x" * 50_000
        for i in range(8):
            cache.put_chapter("b", f"https://x/{i}", f"t{i}", blob)
        cache._max_bytes_override = 250_000

        started = threading.Event()
        release = threading.Event()
        real_vacuum_in_background = cache._vacuum_in_background

        def slow_vacuum_in_background():
            started.set()
            release.wait(5)
            real_vacuum_in_background()

        cache._vacuum_in_background = slow_vacuum_in_background

        t0 = time.monotonic()
        removed = cache.maybe_evict()
        elapsed = time.monotonic() - t0
        assert removed >= 1
        assert elapsed < 2.0  # didn't wait for VACUUM, which is still blocked
        assert started.wait(5)  # the background thread did start it
        assert cache.is_vacuuming()

        # A write made while vacuuming is skipped, not blocked on self._lock.
        t0 = time.monotonic()
        cache.put_chapter("b", "https://x/new", "new", blob)
        assert time.monotonic() - t0 < 2.0
        assert cache.get_chapter("https://x/new") is None

        release.set()
        for _ in range(50):
            if not cache.is_vacuuming():
                break
            time.sleep(0.1)
        assert not cache.is_vacuuming()
        cache.close()

    def test_write_gives_up_when_a_vacuum_starts_after_its_is_vacuuming_check(self, cache):
        """A real bug caught live on the Pi: is_vacuuming() can return False and then the
        background vacuum grabs self._lock before the write reaches it. The write must
        notice the VACUUM while waiting and give up, not wait it out."""
        cache._lock.acquire()  # someone else's quick query; no VACUUM yet
        done = threading.Event()
        worker = threading.Thread(
            target=lambda: (cache.put_chapter("b", "https://x/held", "t", "c"), done.set()),
            daemon=True,
        )
        worker.start()
        time.sleep(0.2)
        assert not done.is_set()          # waiting its turn, as it should
        cache._vacuum_lock.acquire()      # now a VACUUM "starts" and keeps the lock
        try:
            assert done.wait(1.0)         # gave up within a poll or two
        finally:
            cache._vacuum_lock.release()
            cache._lock.release()
        assert cache.get_chapter("https://x/held") is None

    def test_a_short_lock_hold_delays_a_write_instead_of_dropping_it(self, cache):
        """The first version of the guard skipped a write whenever the lock was busy at all,
        so translation workers racing each other silently lost most of their writes."""
        cache._lock.acquire()
        threading.Timer(0.2, cache._lock.release).start()
        cache.put_chapter("b", "https://x/late", "t", "c")
        assert cache.get_chapter("https://x/late") == "c"

    def test_concurrent_translation_writes_are_all_kept(self, cache):
        threads, per = 16, 100

        def work(t):
            for i in range(per):
                cache.put_translation(f"源 {t}-{i}", f"text {t}-{i}", "google", commit=False)

        pool = [threading.Thread(target=work, args=(t,)) for t in range(threads)]
        for th in pool:
            th.start()
        for th in pool:
            th.join()
        cache.flush()
        stored = cache._conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
        assert stored == threads * per
        found = cache.get_translations_bulk([f"源 {t}-{i}" for t in range(threads)
                                             for i in range(per)], ["google"])
        assert len(found) == threads * per

    def test_deletes_during_a_vacuum_are_queued_and_run_after_it(self, cache):
        url = "https://book/1"
        cache.put_chapter(url, f"{url}/c1", "t", "c")
        cache.put_chapter_list(url, [{"url": f"{url}/c1", "title": "t"}])
        cache.put_cover(b"img", source_url=url)
        cache.put_english_chapter_titles(url, [{"url": f"{url}/c1", "title": "Old"}])
        cache.put_english_chapter_titles("https://book/2", [{"url": "x", "title": "Old"}])

        cache._vacuum_lock.acquire()
        cache._lock.acquire()  # what _vacuum_in_background holds during VACUUM
        t0 = time.monotonic()
        cache.purge_book(url)
        cache.put_english_chapter_titles("https://book/2", [{"url": "x", "title": "New"}])
        assert time.monotonic() - t0 < 1.0
        cache._end_vacuum_locked()  # the VACUUM finishes: queued writes run, flag drops
        cache._lock.release()

        assert not cache.is_vacuuming()
        assert cache.get_chapter(f"{url}/c1") is None
        assert cache.get_chapter_list(url) is None
        assert cache.get_cover(source_url=url) is None
        assert cache.get_english_chapter_titles(url) is None
        assert cache.get_english_chapter_titles("https://book/2")[0]["title"] == "New"

    def test_clear_all_lets_other_threads_skip_instead_of_wait(self, cache):
        cache.put_chapter("b", "https://x/1", "t", "c")
        real_vacuum = cache._vacuum_locked
        in_vacuum = threading.Event()
        release = threading.Event()

        def slow_vacuum():
            in_vacuum.set()
            release.wait(5)
            real_vacuum()

        cache._vacuum_locked = slow_vacuum
        clearer = threading.Thread(target=cache.clear_all, daemon=True)
        clearer.start()
        assert in_vacuum.wait(5)
        t0 = time.monotonic()
        assert cache.get_chapter("https://x/1") is None
        cache.delete_cover(cover_url="https://x/cover.jpg")
        assert time.monotonic() - t0 < 1.0
        release.set()
        clearer.join(5)
        assert not cache.is_vacuuming()

    def test_synchronous_is_normal(self, cache):
        assert cache._conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL

    def test_batch_put_translation_visible_after_flush(self, cache):
        cache.put_translation("你好", "Hello", "google", commit=False)
        assert cache.get_translation("你好", "google") == "Hello"
        cache.flush()
        cache2 = NovelCache(cache._db_path)
        try:
            assert cache2.get_translation("你好", "google") == "Hello"
        finally:
            cache2.close()

    def test_clear_chapter_data_keeps_translations(self, cache):
        cache.put_chapter("b", "https://x/1", "t", "c")
        cache.put_translation("你好", "Hello", "google")
        cache.clear_chapter_data()
        assert cache.get_chapter("https://x/1") is None
        assert cache.get_translation("你好", "google") == "Hello"


class TestEvictionCost:
    """The size check runs after every chapter write, so it must be cheap when nothing is over.

    A Raspberry Pi had a 256 MB cap and a 312 MB cache.db whose live data was well under it
    (the file only shrinks on VACUUM). The check compared the file size, found "over", scanned
    every row to measure the data, found it fine, removed nothing, and so repeated those scans
    after every chapter: ~20 s of cache work per chapter.
    """

    @staticmethod
    def _bloated(tmp_path, cap):
        """A cache whose file is far bigger than its cap, but whose rows are not."""
        cache = NovelCache(tmp_path / "cache.db", max_bytes=0)
        blob = "x" * 100_000
        for i in range(60):
            cache.put_chapter("old-book", f"https://old/{i}", "t", blob)
        cache._conn.execute("DELETE FROM chapters")     # rows gone, file keeps its size
        cache._conn.commit()
        cache._max_bytes_override = cap
        assert cache.file_size_bytes() > cap
        return cache

    def test_a_write_under_the_cap_does_not_scan_the_tables(self, tmp_path):
        cache = self._bloated(tmp_path, cap=1_000_000)
        statements = []
        cache._conn.set_trace_callback(statements.append)
        for i in range(5):
            cache.put_chapter("b", f"https://x/{i}", "t", "<p>small</p>")
        scans = [s for s in statements if "SUM(" in s.upper()]
        assert scans == []
        cache.close()

    def test_a_write_under_the_cap_removes_nothing(self, tmp_path):
        cache = self._bloated(tmp_path, cap=1_000_000)
        cache.put_chapter("b", "https://x/1", "t", "<p>small</p>")
        assert cache.get_chapter("https://x/1") == "<p>small</p>"
        assert cache.maybe_evict() == 0
        cache.close()

    def test_the_cap_counts_bytes_not_characters(self, tmp_path):
        """Chinese text is three bytes a character; removing by characters over-deletes."""
        cache = NovelCache(tmp_path / "cache.db", max_bytes=0)
        text = "你" * 20_000                              # 60,000 bytes, 20,000 characters
        for i in range(10):
            cache.put_chapter("b", f"https://x/{i}", "t", text)
        cache._max_bytes_override = 330_000               # room for about five of them
        removed = cache.maybe_evict()
        _wait_until_not_vacuuming(cache)
        kept = sum(1 for i in range(10) if cache.get_chapter(f"https://x/{i}"))
        assert removed >= 1                               # the cap is enforced in bytes
        assert kept >= 3                                  # without wiping the cache
        assert cache._used_bytes_unlocked() <= 330_000
        cache.close()


class TestBrokenCache:
    """A failing cache must never stop a download, but it should not fail silently either."""

    @staticmethod
    def _failing(cache, monkeypatch):
        import sqlite3

        class FullDisk:
            def __getattr__(self, name):
                def fail(*_a, **_k):
                    raise sqlite3.OperationalError('database or disk is full')
                return fail

        monkeypatch.setattr(cache, '_conn', FullDisk())

    def test_a_failing_write_never_raises_and_is_reported_once(self, cache, capsys, monkeypatch):
        from core import utils

        monkeypatch.setattr(utils, '_reported', set())
        self._failing(cache, monkeypatch)
        cache.put_chapter('book', 'https://x/1', 'title', '<p>text</p>')
        cache.put_chapter('book', 'https://x/2', 'title', '<p>text</p>')
        out = capsys.readouterr().out
        assert out.count('Cache: put_chapter failed') == 1
        assert 'database or disk is full' in out and 'continuing without it' in out

    def test_a_failing_read_is_just_a_miss(self, cache, monkeypatch):
        self._failing(cache, monkeypatch)
        assert cache.get_chapter('https://x/1') is None

    def test_each_kind_of_failure_is_reported_separately(self, cache, capsys, monkeypatch):
        from core import utils

        monkeypatch.setattr(utils, '_reported', set())
        self._failing(cache, monkeypatch)
        cache.put_chapter('book', 'https://x/1', 'title', '<p>text</p>')
        cache.put_cover(b'img', cover_url='https://x/c.jpg', source_url='https://x/')
        out = capsys.readouterr().out
        assert 'put_chapter failed' in out and 'put_cover failed' in out
