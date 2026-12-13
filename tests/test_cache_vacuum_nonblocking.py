"""Reproduces the production freeze: a background VACUUM holding NovelCache._lock
must not block reads used in the download/translate hot path (get_chapter,
get_translation, get_translations_bulk, get_cover, get_chapter_list, get_chapter_list_meta,
get_english_chapter_titles, sample_chapter_contents, count_chapters, count_cached_urls,
chapter_text_totals, translation_text_totals) or delete_translations.

Before the fix these used a blocking ``with self._lock:`` and would hang for as long as
the held lock is held - on the Pi, 10+ minutes for a large cache.db. This test holds
self._lock from another thread (simulating an in-progress VACUUM) and asserts every read
method returns its cache-miss default almost instantly instead of blocking.
"""
import threading
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.cache import NovelCache


def make_cache(tmp_path):
    db_path = tmp_path / "cache.db"
    cache = NovelCache(db_path)
    # Seed some real data so a "hit" would be possible if the lock were not held.
    cache.put_chapter("book1", "http://x/1", "T1", "<p>hello</p>")
    cache.put_translation("hello world", "你好世界", "google", commit=True)
    cache.put_cover(b"\x89PNG", cover_url="http://x/cover.png")
    cache.put_chapter_list("http://x/book1", [{"url": "http://x/1", "title": "T1"}])
    cache.put_english_chapter_titles("http://x/book1", [{"url": "http://x/1", "title": "Ch 1"}])
    return cache


def run_while_locked(tmp_path):
    cache = make_cache(tmp_path)

    hold_release = threading.Event()
    acquired = threading.Event()

    def hold_lock():
        with cache._lock:
            acquired.set()
            hold_release.wait(timeout=10)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    assert acquired.wait(timeout=5), "background thread never acquired the lock"

    checks = [
        ("get_chapter", lambda: cache.get_chapter("http://x/1")),
        ("get_translation", lambda: cache.get_translation("hello world", "google")),
        ("get_translations_bulk", lambda: cache.get_translations_bulk(["hello world"], ["google"])),
        ("get_cover", lambda: cache.get_cover(cover_url="http://x/cover.png")),
        ("get_chapter_list", lambda: cache.get_chapter_list("http://x/book1")),
        ("get_chapter_list_meta", lambda: cache.get_chapter_list_meta("http://x/book1")),
        ("get_english_chapter_titles", lambda: cache.get_english_chapter_titles("http://x/book1")),
        ("sample_chapter_contents", lambda: cache.sample_chapter_contents("book1")),
        ("count_chapters", lambda: cache.count_chapters("book1")),
        ("count_cached_urls", lambda: cache.count_cached_urls(["http://x/1"])),
        ("chapter_text_totals", lambda: cache.chapter_text_totals()),
        ("translation_text_totals", lambda: cache.translation_text_totals()),
        ("delete_translations", lambda: cache.delete_translations([("hello world", "google")])),
    ]

    failures = []
    for name, fn in checks:
        start = time.monotonic()
        fn()
        elapsed = time.monotonic() - start
        if elapsed > 0.5:
            failures.append(f"{name} blocked for {elapsed:.2f}s while the lock was held")

    hold_release.set()
    t.join(timeout=5)
    cache.close()

    if failures:
        raise AssertionError("; ".join(failures))
    print("All cache reads returned immediately while the lock was held (cache-miss fallback).")


def main():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        run_while_locked(Path(d))


if __name__ == "__main__":
    main()
