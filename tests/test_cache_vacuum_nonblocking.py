"""Reproduces the production freeze: a VACUUM holding NovelCache._lock must not block the
reads and writes used in the download/translate hot path.

On the Pi a VACUUM of a large cache.db held the lock for 10+ minutes, and every cache call
waited for it, freezing the running download. This holds both locks a real VACUUM holds and
asserts every call returns its miss/skip default (or queues, for deletes) almost instantly.
"""
import threading
import time

import pytest

from core.cache import NovelCache


@pytest.fixture
def cache(tmp_path):
    c = NovelCache(tmp_path / "cache.db")
    c.put_chapter("book1", "http://x/1", "T1", "<p>hello</p>")
    c.put_translation("hello world", "你好世界", "google", commit=True)
    c.put_cover(b"\x89PNG", cover_url="http://x/cover.png")
    c.put_chapter_list("http://x/book1", [{"url": "http://x/1", "title": "T1"}])
    c.put_english_chapter_titles("http://x/book1", [{"url": "http://x/1", "title": "Ch 1"}])
    yield c
    c.close()


@pytest.fixture
def vacuuming(cache):
    """Hold what _vacuum_in_background holds while VACUUM runs."""
    acquired = threading.Event()
    release = threading.Event()

    def hold():
        with cache._vacuum_lock, cache._lock:
            acquired.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert acquired.wait(5)
    yield
    release.set()
    holder.join(5)


CALLS = [
    ("get_chapter", lambda c: c.get_chapter("http://x/1")),
    ("get_translation", lambda c: c.get_translation("hello world", "google")),
    ("get_translations_bulk", lambda c: c.get_translations_bulk(["hello world"], ["google"])),
    ("get_cover", lambda c: c.get_cover(cover_url="http://x/cover.png")),
    ("get_chapter_list", lambda c: c.get_chapter_list("http://x/book1")),
    ("get_chapter_list_meta", lambda c: c.get_chapter_list_meta("http://x/book1")),
    ("get_english_chapter_titles", lambda c: c.get_english_chapter_titles("http://x/book1")),
    ("sample_chapter_contents", lambda c: c.sample_chapter_contents("book1")),
    ("count_chapters", lambda c: c.count_chapters("book1")),
    ("count_cached_urls", lambda c: c.count_cached_urls(["http://x/1"])),
    ("chapter_text_totals", lambda c: c.chapter_text_totals()),
    ("translation_text_totals", lambda c: c.translation_text_totals()),
    ("put_chapter", lambda c: c.put_chapter("book1", "http://x/2", "T2", "<p>2</p>")),
    ("put_translation", lambda c: c.put_translation("a", "b", "google")),
    ("flush", lambda c: c.flush()),
    ("maybe_evict", lambda c: c.maybe_evict()),
    ("delete_translations", lambda c: c.delete_translations([("hello world", "google")])),
    ("clear_book", lambda c: c.clear_book("book1")),
    ("delete_cover", lambda c: c.delete_cover(cover_url="http://x/cover.png")),
    ("delete_chapter_list", lambda c: c.delete_chapter_list("http://x/book1")),
    ("put_english_chapter_titles",
     lambda c: c.put_english_chapter_titles("http://x/book1", [{"url": "http://x/1", "title": "A"}])),
    ("delete_english_chapter_titles", lambda c: c.delete_english_chapter_titles("http://x/book1")),
    ("purge_book", lambda c: c.purge_book("http://x/book1", cover_url="http://x/cover.png")),
]


@pytest.mark.parametrize("name,call", CALLS, ids=[name for name, _ in CALLS])
def test_cache_call_does_not_wait_for_a_vacuum(cache, vacuuming, name, call):
    start = time.monotonic()
    call(cache)
    assert time.monotonic() - start < 0.5, f"{name} waited for the VACUUM"
