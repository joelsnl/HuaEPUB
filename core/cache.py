# Author: joelsnl and Anthropic Claude
"""
SQLite-backed persistent caches.

Local-only database (cache.db in ~/.huaepub/):

- chapters: successfully downloaded chapter HTML, keyed by chapter URL.
- translations: translated / polished text segments, keyed by (backend, source).
- covers: cover image bytes, keyed by cover URL (or book source_url fallback).
- chapter_lists: TOC snapshots for faster library update checks.
- chapter_titles_en: English chapter titles from a translated build, keyed by chapter URL.

Size cap: settings cache_max_mb (default 2048; 0 = unlimited). Nothing is
timer-cleared. When over the cap, oldest stored chapter HTML is deleted
first, then covers, then TOCs, then translations. Help → Cache… is the UI.

Translation writes may be batched (put_translation(..., commit=False) +
flush()) so a long Google pass is not one SQLite commit per segment.

All methods are thread-safe (single connection guarded by a lock) and
never raise - a broken cache degrades to "no cache", not a crash.

While a VACUUM compacts the file (minutes on a Raspberry Pi's SD card), reads
return a miss and puts are skipped instead of waiting; deletes and the English
title list are queued and run right after it. Outside a VACUUM every call
waits its turn for the lock, so concurrent translation workers lose nothing.
"""

import contextlib
import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from core.utils import report_once


def _cache_write_failed(action: str, exc: Exception) -> None:
    """The cache is best effort (a failing cache must not stop a download), but say so once."""
    report_once(f"cache:{action}",
                f"  Cache: {action} failed ({type(exc).__name__}: {exc}); continuing without it.")


_WS = re.compile(r"\s+")
_TAG_STRIP = re.compile(r"<[^>]+>")
_CHAPTER_FP_PREFIX = "\x01ch\x01"
_IN_BATCH = 400


def _in_clause_batches(
    items: Sequence[Any], batch_size: int = _IN_BATCH
) -> Iterator[Tuple[List[Any], str]]:
    """Yield (batch, placeholders) for SQLite IN clauses (max ~999 variables)."""
    for i in range(0, len(items), batch_size):
        batch = list(items[i : i + batch_size])
        if batch:
            yield batch, ",".join("?" * len(batch))


def normalize_cache_source(text: str) -> str:
    """Collapse whitespace so equivalent paragraphs share a cache key."""
    return _WS.sub(" ", (text or "").strip())


def chapter_fingerprint(html: str) -> str:
    """Stable hash of cleaned chapter HTML for a chapter-level cache row."""
    return hashlib.sha256((html or "").encode("utf-8")).hexdigest()


class NovelCache:
    """Persistent local cache for chapters, translations, covers, and TOCs."""

    _COMMIT_BATCH = 200
    _LOCK_POLL = 0.05

    def __init__(self, db_path, max_bytes: Optional[int] = None):
        self._lock = threading.Lock()
        self._conn = None
        self._db_path = Path(db_path)
        self._max_bytes_override = max_bytes
        self._pending = 0
        # Held for the whole of a VACUUM (background or Help -> Cache... clear), always
        # acquired before self._lock. See _lock_unless_vacuuming.
        self._vacuum_lock = threading.Lock()
        # Deletes asked for during a VACUUM; run by _end_vacuum_locked before it releases
        # _vacuum_lock, so no put can land between the VACUUM and the delete.
        self._deferred_lock = threading.Lock()
        self._deferred: List[Tuple[str, List[Tuple[str, tuple]]]] = []
        try:
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            # WAL's standard pairing: commits stop fsyncing (checkpoints still do). A power
            # cut can lose the last few commits but never corrupts the file, and everything
            # here can be fetched or translated again. Fewer fsyncs matter on an SD card.
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS chapters (
                    url        TEXT PRIMARY KEY,
                    book_key   TEXT,
                    title      TEXT,
                    content    TEXT,
                    fetched_at REAL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS translations (
                    key        TEXT PRIMARY KEY,
                    backend    TEXT,
                    source     TEXT,
                    translated TEXT,
                    created_at REAL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS covers (
                    key          TEXT PRIMARY KEY,
                    url          TEXT,
                    data         BLOB,
                    content_type TEXT,
                    fetched_at   REAL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS chapter_lists (
                    source_url TEXT PRIMARY KEY,
                    payload    TEXT,
                    fetched_at REAL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS chapter_titles_en (
                    source_url TEXT PRIMARY KEY,
                    payload    TEXT
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chapters_book ON chapters(book_key)"
            )
            # maybe_evict's eviction loop re-runs "ORDER BY COALESCE(<col>, 0) ASC LIMIT 1"
            # once per row removed; without a matching index that is a full table scan
            # every time (confirmed with EXPLAIN QUERY PLAN: a plain index on the column
            # is not enough, SQLite only uses an index whose expression matches the
            # ORDER BY exactly), which on a large table on slow disk made eviction itself
            # the slow part, not just the VACUUM after it.
            # A previous version of this code created a plain-column index under these
            # names, which this query shape never uses (see below); drop it once so it
            # stops costing writes for nothing. A fresh or already-migrated database
            # never has it, so this is a cheap no-op in the common case.
            for stale in (
                "idx_chapters_fetched_at", "idx_covers_fetched_at",
                "idx_chapter_lists_fetched_at", "idx_translations_created_at",
            ):
                self._conn.execute(f"DROP INDEX IF EXISTS {stale}")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chapters_fetched_coalesce "
                "ON chapters(COALESCE(fetched_at, 0))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_covers_fetched_coalesce "
                "ON covers(COALESCE(fetched_at, 0))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chapter_lists_fetched_coalesce "
                "ON chapter_lists(COALESCE(fetched_at, 0))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_translations_created_coalesce "
                "ON translations(COALESCE(created_at, 0))"
            )
            self._conn.commit()
        except Exception as e:
            print(f"Warning: chapter/translation cache unavailable: {e}")
            self._conn = None

    # ------------------------------------------------------------------
    # Chapters
    # ------------------------------------------------------------------

    def get_chapter(self, url: str) -> Optional[str]:
        """Return cached chapter HTML for a URL, or None (also while a VACUUM
        runs - see _lock_unless_vacuuming)."""
        if not self._conn or not url:
            return None
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return None
                row = self._conn.execute(
                    "SELECT content FROM chapters WHERE url = ?", (url,)
                ).fetchone()
            return row[0] if row else None
        except Exception:
            return None

    def is_vacuuming(self) -> bool:
        """True while a VACUUM is compacting the database. Puts check it up front
        so a skipped write wastes no work (building the payload, json.dumps)."""
        return self._vacuum_lock.locked()

    @contextlib.contextmanager
    def _lock_unless_vacuuming(self):
        """Hold self._lock for the body (yield True), or give up while a VACUUM runs (False).

        Waits for ordinary holders: another thread's query or commit takes milliseconds,
        and translation runs many workers that all read and write here. Giving up on any
        busy lock (the first version of this guard) dropped ~94% of 32 threads' writes and
        turned cached chapters into false misses. Only a VACUUM holds the lock for minutes
        (10+ on a Raspberry Pi's SD card); then a miss or a skipped put is cheaper than a
        frozen download. _vacuum_lock is taken before the VACUUM takes self._lock, so a
        caller waiting here always sees is_vacuuming() by the time the VACUUM holds it.
        """
        got = False
        while not got:
            got = self._lock.acquire(timeout=self._LOCK_POLL)
            if not got and self.is_vacuuming():
                break
        try:
            yield got
        finally:
            if got:
                self._lock.release()

    def _write_or_defer(self, action: str, statements: List[Tuple[str, tuple]]) -> None:
        """Run ``statements`` in one commit, or queue them to run right after a VACUUM.

        For deletes and the English title list: unlike a skipped put, a lost delete leaves
        a removed book's data behind and a lost title list leaves the book in Chinese.
        """
        if not self._conn or not statements:
            return
        while True:
            with self._deferred_lock:
                if self.is_vacuuming():
                    self._deferred.append((action, statements))
                    return
            try:
                with self._lock_unless_vacuuming() as got:
                    if got:
                        self._run_statements_locked(statements)
                        return
            except Exception as exc:
                _cache_write_failed(action, exc)
                return
            # A VACUUM started between the check and the lock: queue it on the next pass.

    def _run_statements_locked(self, statements: List[Tuple[str, tuple]]) -> None:
        for sql, params in statements:
            self._conn.execute(sql, params)
        self._conn.commit()
        self._pending = 0

    def _end_vacuum_locked(self) -> None:
        """Run deletes queued during the VACUUM, then release _vacuum_lock. Caller holds
        self._lock, so no put can land between the VACUUM and these deletes."""
        with self._deferred_lock:
            queued, self._deferred = self._deferred, []
            for action, statements in queued:
                try:
                    if self._conn is not None:
                        self._run_statements_locked(statements)
                except Exception as exc:
                    _cache_write_failed(action, exc)
            self._vacuum_lock.release()

    def put_chapter(self, book_key: str, url: str, title: str, content: str):
        """Store successfully downloaded chapter HTML."""
        if not self._conn or not url or not content or self.is_vacuuming():
            return
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return
                self._conn.execute(
                    "INSERT OR REPLACE INTO chapters (url, book_key, title, content, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (url, book_key or '', title or '', content, time.time())
                )
                self._conn.commit()
                self._pending = 0
            self.maybe_evict()
        except Exception as exc:
            _cache_write_failed("put_chapter", exc)

    def sample_chapter_contents(
        self,
        book_key: str,
        limit: int = 8,
        max_chars: int = 20000,
    ) -> List[str]:
        """First/last cached chapter HTML for a book. Does not load the whole novel."""
        if not self._conn or not book_key:
            return []
        take = max(1, min(int(limit or 8), 16))
        first_n = max(1, take // 2)
        last_n = max(1, take - first_n)
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return []
                head = self._conn.execute(
                    "SELECT content FROM chapters WHERE book_key = ? AND content != '' "
                    "ORDER BY rowid ASC LIMIT ?",
                    (book_key, first_n),
                ).fetchall()
                tail = self._conn.execute(
                    "SELECT content FROM chapters WHERE book_key = ? AND content != '' "
                    "ORDER BY rowid DESC LIMIT ?",
                    (book_key, last_n),
                ).fetchall()
        except Exception:
            return []
        out: List[str] = []
        seen: set[str] = set()
        for row in list(head) + list(reversed(list(tail))):
            blob = (row[0] if row else "") or ""
            if not blob:
                continue
            key = blob[:200]
            if key in seen:
                continue
            seen.add(key)
            out.append(blob[:max_chars])
        return out

    def estimate_read_characters(self, book_key: str, read_count: int, sample_limit: int = 8) -> int:
        """Rough characters actually read so far in one book (tags stripped): a small cached
        sample's average chapter length times how many chapters are marked read. For the stats
        page - distinct from the whole-cache estimate in :meth:`chapter_text_totals`, which
        counts everything cached whether or not it's been opened.
        """
        if read_count <= 0:
            return 0
        sample = self.sample_chapter_contents(book_key, limit=sample_limit)
        if not sample:
            return 0
        lengths = [len(_TAG_STRIP.sub("", s)) for s in sample]
        avg_chars = sum(lengths) / len(lengths)
        return int(avg_chars * read_count)

    def count_chapters(self, book_key: str) -> int:
        """Number of cached chapters for a book."""
        if not self._conn:
            return 0
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return 0
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM chapters WHERE book_key = ?", (book_key,)
                ).fetchone()
            return row[0] if row else 0
        except Exception:
            return 0

    def count_cached_urls(self, urls: List[str]) -> int:
        """How many of the given chapter URLs are already in the cache."""
        if not self._conn or not urls:
            return 0
        try:
            total = 0
            # SQLite default variable limit is 999 — batch conservatively
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return 0
                for batch, placeholders in _in_clause_batches(
                    [u for u in urls if u]
                ):
                    row = self._conn.execute(
                        f"SELECT COUNT(*) FROM chapters WHERE url IN ({placeholders})",
                        batch,
                    ).fetchone()
                    total += row[0] if row else 0
            return total
        except Exception:
            return 0

    def chapter_text_totals(self, sample_limit: int = 24) -> Dict[str, int]:
        """Rough total cached chapters and characters (tags stripped), for the stats page.

        ``COUNT(*)`` alone is cheap (the ``url`` primary key index covers it), but
        ``SUM(LENGTH(content))`` is not: it forces SQLite to read every chapter's full HTML off
        disk, following overflow pages for each one. On a cache built up over months (chapters
        scattered across a fragmented WAL file) that full-column scan took real users about a
        minute. So the character count is estimated instead, the same way
        :meth:`sample_chapter_contents` already samples: average stripped length over a small
        sample, times the (cheap) row count. See the module docstring on why a full scan per
        *chapter* would be worse still; this is the whole-table version of the same mistake.
        """
        if not self._conn:
            return {"chapters": 0, "characters": 0}
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return {"chapters": 0, "characters": 0}
                row = self._conn.execute("SELECT COUNT(*) FROM chapters").fetchone()
                sample = self._conn.execute(
                    "SELECT content FROM chapters WHERE content != '' "
                    "ORDER BY rowid DESC LIMIT ?",
                    (sample_limit,),
                ).fetchall()
            total_chapters = int(row[0]) if row else 0
            if not sample or not total_chapters:
                return {"chapters": total_chapters, "characters": 0}
            lengths = [len(_TAG_STRIP.sub("", (r[0] if r else "") or "")) for r in sample]
            avg_chars = sum(lengths) / len(lengths)
            return {"chapters": total_chapters, "characters": int(avg_chars * total_chapters)}
        except Exception:
            return {"chapters": 0, "characters": 0}

    def translation_text_totals(self, sample_limit: int = 24) -> Dict[str, int]:
        """Rough total translated segments, characters and words, for the stats page.

        Same reasoning as :meth:`chapter_text_totals`: a fast ``COUNT(*)`` (the ``key`` primary
        key index covers it), with characters and words estimated from a small sample's
        averages rather than summing every row's text.
        """
        if not self._conn:
            return {"segments": 0, "words": 0, "characters": 0}
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return {"segments": 0, "words": 0, "characters": 0}
                row = self._conn.execute("SELECT COUNT(*) FROM translations").fetchone()
                sample = self._conn.execute(
                    "SELECT translated FROM translations WHERE translated != '' "
                    "ORDER BY rowid DESC LIMIT ?",
                    (sample_limit,),
                ).fetchall()
            total_segments = int(row[0]) if row else 0
            if not sample or not total_segments:
                return {"segments": total_segments, "words": 0, "characters": 0}
            texts = [(r[0] if r else "") or "" for r in sample]
            avg_chars = sum(len(t) for t in texts) / len(texts)
            avg_words = sum(len(t.split()) for t in texts) / len(texts)
            return {
                "segments": total_segments,
                "words": int(avg_words * total_segments),
                "characters": int(avg_chars * total_segments),
            }
        except Exception:
            return {"segments": 0, "words": 0, "characters": 0}

    def clear_book(self, book_key: str):
        """Drop all cached chapters for a book (force fresh download)."""
        self._write_or_defer(
            "clear_book", [("DELETE FROM chapters WHERE book_key = ?", (book_key,))]
        )

    def delete_cover(self, cover_url: str = "", source_url: str = ""):
        key = self.cover_key(cover_url, source_url)
        if not key:
            return
        self._write_or_defer("delete_cover", [("DELETE FROM covers WHERE key = ?", (key,))])

    def delete_chapter_list(self, source_url: str):
        if not source_url:
            return
        self._write_or_defer(
            "delete_chapter_list",
            [("DELETE FROM chapter_lists WHERE source_url = ?", (source_url.strip(),))],
        )

    def purge_book(self, source_url: str, cover_url: str = ""):
        """Drop chapter HTML, TOC snapshot, English titles, and cover bytes for one novel."""
        url = (source_url or "").strip()
        if url:
            self.clear_book(url)
            self.delete_chapter_list(url)
            self.delete_english_chapter_titles(url)
            self.delete_cover(source_url=url)
        if cover_url:
            self.delete_cover(cover_url=cover_url)

    # ------------------------------------------------------------------
    # Translations
    # ------------------------------------------------------------------

    @staticmethod
    def _translation_key(source: str, backend: str) -> str:
        payload = f"{backend}\x00{normalize_cache_source(source)}".encode('utf-8')
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _legacy_translation_key(source: str, backend: str) -> str:
        payload = f"{backend}\x00{source.strip()}".encode('utf-8')
        return hashlib.sha256(payload).hexdigest()

    def _lookup_keys(self, source: str, backend: str) -> List[str]:
        keys = [self._translation_key(source, backend)]
        legacy = self._legacy_translation_key(source, backend)
        if legacy != keys[0]:
            keys.append(legacy)
        return keys

    def get_translation(self, source: str, backend: str) -> Optional[str]:
        """Return cached translation for a source text, or None."""
        if not self._conn or not source:
            return None
        try:
            keys = self._lookup_keys(source, backend)
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return None
                for key in keys:
                    row = self._conn.execute(
                        "SELECT translated FROM translations WHERE key = ?", (key,)
                    ).fetchone()
                    if row:
                        return row[0]
            return None
        except Exception:
            return None

    def get_translations_bulk(
        self,
        sources: Sequence[str],
        backends: Sequence[str],
    ) -> Dict[str, str]:
        """
        Map stripped source → first matching translation.

        ``backends`` is priority order (primary, then legacy aliases).
        Tries the normalized key, then the older strip-only key.
        """
        if not self._conn or not sources or not backends:
            return {}
        key_to_source: Dict[str, str] = {}
        ordered_keys: List[str] = []
        for raw in sources:
            if not raw or not str(raw).strip():
                continue
            src = str(raw)
            stripped = src.strip()
            for backend in backends:
                if not backend:
                    continue
                for key in self._lookup_keys(src, backend):
                    if key in key_to_source:
                        continue
                    key_to_source[key] = stripped
                    ordered_keys.append(key)
        if not ordered_keys:
            return {}
        found: Dict[str, str] = {}
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return {}
                for batch, placeholders in _in_clause_batches(ordered_keys):
                    rows = self._conn.execute(
                        f"SELECT key, translated FROM translations "
                        f"WHERE key IN ({placeholders})",
                        batch,
                    ).fetchall()
                    by_key = {row[0]: row[1] for row in rows if row and row[1]}
                    for key in batch:
                        src = key_to_source.get(key)
                        if not src or src in found:
                            continue
                        hit = by_key.get(key)
                        if hit:
                            found[src] = hit
            return found
        except Exception:
            return {}

    def put_translation(self, source: str, translated: str, backend: str, commit: bool = True):
        """Store a successful translation. Pass commit=False to batch, then flush()."""
        if not self._conn or not source or not translated or self.is_vacuuming():
            return
        try:
            key = self._translation_key(source, backend)
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return
                self._conn.execute(
                    "INSERT OR REPLACE INTO translations (key, backend, source, translated, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, backend, source, translated, time.time())
                )
                self._pending += 1
                if commit or self._pending >= self._COMMIT_BATCH:
                    self._conn.commit()
                    self._pending = 0
            if commit:
                self.maybe_evict()
        except Exception as exc:
            _cache_write_failed("put_translation", exc)

    def flush(self):
        """Commit batched translation writes."""
        if not self._conn or self.is_vacuuming():
            return
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return
                if self._pending:
                    self._conn.commit()
                    self._pending = 0
            self.maybe_evict()
        except Exception as exc:
            _cache_write_failed("flush", exc)

    def delete_translation(self, source: str, backend: str):
        """Drop a cached translation (used before retrying failed segments)."""
        self.delete_translations([(source, backend)])

    def delete_translations(self, items: Sequence[Tuple[str, str]]) -> None:
        """Drop many (source, backend) rows in one commit."""
        if not self._conn or not items:
            return
        keys: List[str] = []
        seen = set()
        for source, backend in items:
            if not source or not backend:
                continue
            for key in self._lookup_keys(str(source), str(backend)):
                if key in seen:
                    continue
                seen.add(key)
                keys.append(key)
        if not keys:
            return
        self._write_or_defer("delete_translations", [
            (f"DELETE FROM translations WHERE key IN ({placeholders})", tuple(batch))
            for batch, placeholders in _in_clause_batches(keys)
        ])

    def get_chapter_translation(
        self, fingerprint: str, backend: str
    ) -> Optional[List[str]]:
        """Translated node list for a cleaned-HTML fingerprint, or None."""
        if not fingerprint or not backend:
            return None
        raw = self.get_translation(
            f"{_CHAPTER_FP_PREFIX}{fingerprint}", f"chapter:{backend}"
        )
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            return None
        return data

    def put_chapter_translation(
        self,
        fingerprint: str,
        backend: str,
        texts: Sequence[str],
        commit: bool = False,
    ) -> None:
        if not fingerprint or not backend or not texts:
            return
        try:
            payload = json.dumps(list(texts), ensure_ascii=False)
        except Exception:
            return
        self.put_translation(
            f"{_CHAPTER_FP_PREFIX}{fingerprint}",
            payload,
            f"chapter:{backend}",
            commit=commit,
        )

    def delete_chapter_translation(self, fingerprint: str, backend: str) -> None:
        if not fingerprint or not backend:
            return
        self.delete_translation(
            f"{_CHAPTER_FP_PREFIX}{fingerprint}", f"chapter:{backend}"
        )

    # ------------------------------------------------------------------
    # Covers (local only)
    # ------------------------------------------------------------------

    @staticmethod
    def cover_key(cover_url: str = "", source_url: str = "") -> str:
        """Stable key: prefer cover URL, else book source URL."""
        raw = (cover_url or source_url or "").strip()
        if not raw:
            return ""
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get_cover(self, cover_url: str = "", source_url: str = "") -> Optional[bytes]:
        """Return cached cover image bytes, or None."""
        key = self.cover_key(cover_url, source_url)
        if not self._conn or not key:
            return None
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return None
                row = self._conn.execute(
                    "SELECT data FROM covers WHERE key = ?", (key,)
                ).fetchone()
            data = row[0] if row else None
            return bytes(data) if data else None
        except Exception:
            return None

    def put_cover(
        self,
        data: bytes,
        cover_url: str = "",
        source_url: str = "",
        content_type: str = "",
    ):
        """Store cover image bytes locally."""
        key = self.cover_key(cover_url, source_url)
        if not self._conn or not key or not data or self.is_vacuuming():
            return
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return
                self._conn.execute(
                    "INSERT OR REPLACE INTO covers (key, url, data, content_type, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        key,
                        (cover_url or source_url or "").strip(),
                        bytes(data),
                        content_type or "",
                        time.time(),
                    ),
                )
                self._conn.commit()
                self._pending = 0
            self.maybe_evict()
        except Exception as exc:
            _cache_write_failed("put_cover", exc)

    # ------------------------------------------------------------------
    # Chapter lists / TOC snapshots (local only)
    # ------------------------------------------------------------------

    def get_chapter_list_meta(
        self, source_url: str
    ) -> Optional[Tuple[List[Dict[str, str]], float]]:
        """Return (TOC rows, fetched_at) or None."""
        if not self._conn or not source_url:
            return None
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return None
                row = self._conn.execute(
                    "SELECT payload, fetched_at FROM chapter_lists WHERE source_url = ?",
                    (source_url.strip(),),
                ).fetchone()
            if not row or not row[0]:
                return None
            data = json.loads(row[0])
            if not isinstance(data, list):
                return None
            out: List[Dict[str, str]] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                url = (item.get("url") or "").strip()
                if not url:
                    continue
                out.append({"url": url, "title": (item.get("title") or "")})
            if not out:
                return None
            try:
                fetched_at = float(row[1] or 0)
            except (TypeError, ValueError):
                fetched_at = 0.0
            return out, fetched_at
        except Exception:
            return None

    def get_chapter_list(
        self, source_url: str, *, max_age: Optional[float] = None
    ) -> Optional[List[Dict[str, str]]]:
        """Return cached TOC as list of {url, title}, or None.

        If ``max_age`` is set, ignore snapshots older than that many seconds.
        """
        meta = self.get_chapter_list_meta(source_url)
        if not meta:
            return None
        rows, fetched_at = meta
        if max_age is not None:
            try:
                age = time.time() - float(fetched_at or 0)
            except (TypeError, ValueError):
                return None
            if age < 0 or age > float(max_age):
                return None
        return rows

    def put_chapter_list(
        self, source_url: str, chapters: List[Any], *, fetched_at: Optional[float] = None
    ):
        """
        Store a TOC snapshot. Accepts Chapter-like objects or {url, title} dicts.
        """
        if not self._conn or not source_url or not chapters or self.is_vacuuming():
            return
        try:
            payload = []
            for ch in chapters:
                if isinstance(ch, dict):
                    url = (ch.get("url") or "").strip()
                    title = ch.get("title") or ""
                else:
                    url = (getattr(ch, "url", None) or "").strip()
                    title = getattr(ch, "title", "") or ""
                if url:
                    payload.append({"url": url, "title": title})
            if not payload:
                return
            stored_at = time.time() if fetched_at is None else float(fetched_at)
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return
                self._conn.execute(
                    "INSERT OR REPLACE INTO chapter_lists (source_url, payload, fetched_at) "
                    "VALUES (?, ?, ?)",
                    (source_url.strip(), json.dumps(payload, ensure_ascii=False), stored_at),
                )
                self._conn.commit()
                self._pending = 0
            self.maybe_evict()
        except Exception as exc:
            _cache_write_failed("put_chapter_list", exc)

    def get_english_chapter_titles(self, source_url: str) -> Optional[List[Dict[str, str]]]:
        """English titles saved after a translated build, or None if we have not saved any.

        Each row is ``{url, title}``. An empty title means that chapter stayed Chinese.
        """
        if not self._conn or not source_url:
            return None
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return None
                row = self._conn.execute(
                    "SELECT payload FROM chapter_titles_en WHERE source_url = ?",
                    (source_url.strip(),),
                ).fetchone()
            if not row:
                return None
            data = json.loads(row[0] or "[]")
            if not isinstance(data, list):
                return None
            out: List[Dict[str, str]] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                url = (item.get("url") or "").strip()
                if not url:
                    continue
                out.append({"url": url, "title": item.get("title") or ""})
            return out
        except Exception:
            return None

    def put_english_chapter_titles(self, source_url: str, rows: List[Any]):
        """Replace the English title list for one book. Does not touch the site TOC."""
        if not self._conn or not source_url:
            return
        try:
            payload = []
            for item in rows or []:
                if isinstance(item, dict):
                    url = (item.get("url") or "").strip()
                    title = item.get("title") or ""
                else:
                    url = (getattr(item, "url", None) or "").strip()
                    title = getattr(item, "title", "") or ""
                if url:
                    payload.append({"url": url, "title": title})
            encoded = json.dumps(payload, ensure_ascii=False)
        except Exception as exc:
            _cache_write_failed("put_english_chapter_titles", exc)
            return
        self._write_or_defer("put_english_chapter_titles", [(
            "INSERT OR REPLACE INTO chapter_titles_en (source_url, payload) VALUES (?, ?)",
            (source_url.strip(), encoded),
        )])

    def delete_english_chapter_titles(self, source_url: str):
        if not source_url:
            return
        self._write_or_defer(
            "delete_english_chapter_titles",
            [("DELETE FROM chapter_titles_en WHERE source_url = ?", (source_url.strip(),))],
        )

    # ------------------------------------------------------------------
    # Size cap / LRU eviction
    # ------------------------------------------------------------------

    def file_size_bytes(self) -> int:
        """On-disk size of cache.db plus WAL/SHM sidecars."""
        total = 0
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self._db_path) + suffix) if suffix else self._db_path
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                pass
        return total

    def _cap_bytes(self) -> int:
        if self._max_bytes_override is not None:
            return max(0, int(self._max_bytes_override))
        try:
            from core.settings import get_setting
            mb = int(get_setting("cache_max_mb") or 0)
        except Exception:
            mb = 2048
        if mb <= 0:
            return 0
        return mb * 1024 * 1024

    def _row_bytes_sql(self, table: str) -> str:
        """SQL for how many bytes one row of ``table`` takes. CAST makes LENGTH count bytes:
        on TEXT it counts characters, and a Chinese character is three bytes."""
        if table == "chapters":
            return "COALESCE(LENGTH(CAST(content AS BLOB)), 0)"
        if table == "covers":
            return "COALESCE(LENGTH(data), 0)"
        if table == "chapter_lists":
            return "COALESCE(LENGTH(CAST(payload AS BLOB)), 0)"
        if table == "translations":
            return ("COALESCE(LENGTH(CAST(source AS BLOB)), 0) + "
                    "COALESCE(LENGTH(CAST(translated AS BLOB)), 0)")
        return "0"

    def _used_bytes_unlocked(self) -> int:
        """Bytes of cache.db that hold data: pages in use, free pages not counted.

        This is what the cap is checked against. It costs three PRAGMAs, not a scan of every
        row, because it runs after every cached chapter. (The file itself only shrinks on
        VACUUM, so comparing the file size with the cap made a database that holds little but
        was never vacuumed look "over" forever, and measuring it row by row cost ~20 s per
        chapter on a Raspberry Pi's SD card.)
        """
        pages = self._conn.execute("PRAGMA page_count").fetchone()[0]
        free = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
        return max(0, (int(pages) - int(free)) * int(page_size))

    def maybe_evict(self) -> int:
        """
        If cache.db is over the size cap, delete oldest rows until it fits.

        Order: chapter HTML, then covers, then TOC snapshots, then translations
        as a last resort. Returns how many rows were removed.

        "Over" means the bytes in use (``_used_bytes_unlocked``), not the file size: freed
        pages and the WAL only leave the file on VACUUM / checkpoint, and measuring the data
        row by row after every write is too slow on a Raspberry Pi.
        """
        if not self._conn or self.is_vacuuming():
            return 0
        cap = self._cap_bytes()
        if cap <= 0:
            return 0
        target_payload = max(int(cap * 0.85), cap - 8 * 1024 * 1024)
        removed = 0
        stages = (
            ("chapters", "url", "fetched_at"),
            ("covers", "key", "fetched_at"),
            ("chapter_lists", "source_url", "fetched_at"),
            ("translations", "key", "created_at"),
        )
        try:
            with self._lock_unless_vacuuming() as got:
                if not got:
                    return 0
                payload = self._used_bytes_unlocked()
                if payload <= cap:
                    return 0  # the usual case: no commit, no scan
                if self._pending:
                    self._conn.commit()
                    self._pending = 0
                for table, pk, col in stages:
                    size_sql = self._row_bytes_sql(table)
                    while payload > target_payload:
                        row = self._conn.execute(
                            f"SELECT {pk}, {size_sql} FROM {table} "
                            f"ORDER BY COALESCE({col}, 0) ASC LIMIT 1"
                        ).fetchone()
                        if not row:
                            break
                        self._conn.execute(
                            f"DELETE FROM {table} WHERE {pk} = ?", (row[0],)
                        )
                        payload -= int(row[1] or 0)
                        removed += 1
                    if payload <= target_payload:
                        break
                if removed:
                    self._conn.commit()
            if removed:
                cap_mb = cap / (1024 * 1024)
                print(f"Cache was over {cap_mb:.0f} MB; removed {removed} oldest entries.")
                # Freed pages only leave the file on VACUUM, and the WAL only shrinks on
                # checkpoint; both can take minutes on a slow disk with a large cache.db
                # (observed: 10+ minutes on a Raspberry Pi's SD card). Deferred to a
                # background thread, guarded by self._vacuum_lock, so the caller (a Check
                # or download loop that must stay responsive to Cancel) never blocks on
                # it: see _lock_unless_vacuuming.
                if self._vacuum_lock.acquire(blocking=False):
                    threading.Thread(target=self._vacuum_in_background, daemon=True).start()
        except Exception as e:
            print(f"Warning: cache eviction failed: {e}")
        return removed

    def _vacuum_locked(self) -> None:
        """VACUUM and shrink the WAL. Caller holds _vacuum_lock and self._lock."""
        if self._pending:
            # VACUUM refuses to run inside the open transaction a batched put leaves.
            self._conn.commit()
            self._pending = 0
        self._conn.execute("VACUUM")
        self._conn.commit()
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _vacuum_in_background(self) -> None:
        with self._lock:
            try:
                if self._conn is not None:
                    self._vacuum_locked()
                    now_mb = self.file_size_bytes() / (1024 * 1024)
                    print(f"Cache vacuum finished. Now {now_mb:.1f} MB.")
            except Exception as e:
                print(f"Warning: cache vacuum failed: {e}")
            finally:
                self._end_vacuum_locked()

    def _clear_tables(self, action: str, tables: Sequence[str]) -> None:
        """Delete every row of ``tables`` and VACUUM, holding _vacuum_lock throughout so
        other threads skip or queue (as for a background VACUUM) instead of waiting."""
        if not self._conn:
            return
        self._vacuum_lock.acquire()
        with self._lock:
            try:
                for table in tables:
                    self._conn.execute(f"DELETE FROM {table}")
                self._conn.commit()
                self._pending = 0
                self._vacuum_locked()
            except Exception as exc:
                _cache_write_failed(action, exc)
            finally:
                self._end_vacuum_locked()

    def clear_chapter_data(self):
        """Drop chapter HTML, covers, and TOC snapshots. Keep translations."""
        self._clear_tables("clear_chapter_data", ("chapters", "covers", "chapter_lists"))

    def clear_all(self):
        """Drop every cache table, including translations."""
        self._clear_tables("clear_all", (
            "chapters", "covers", "chapter_lists", "chapter_titles_en", "translations",
        ))

    def close(self):
        if self._conn:
            try:
                with self._lock:
                    if self._pending:
                        self._conn.commit()
                        self._pending = 0
                    self._conn.close()
            except Exception as exc:
                _cache_write_failed("close", exc)
            self._conn = None


_LATIN = re.compile(r"[A-Za-z]")
_PLACEHOLDER_CHAPTER = re.compile(r"^Chapter \d+$")


def english_chapter_title(text: str) -> str:
    """A chapter title worth showing in English, or "" when it is still Chinese.

    ``Chapter 12`` with nothing after it is the placeholder used when an EPUB
    item has no title, so it is not stored over the real Chinese name.
    """
    from core.cleaner import is_chinese

    collapsed = " ".join((text or "").split())
    if (
        not collapsed
        or is_chinese(collapsed)
        or not _LATIN.search(collapsed)
        or _PLACEHOLDER_CHAPTER.fullmatch(collapsed)
    ):
        return ""
    return collapsed


def save_english_chapter_title(cache, source_url: str, url: str, title: str) -> None:
    """Keep one English chapter title. Other chapters in the list stay as they were."""
    shown = english_chapter_title(title)
    chapter_url = (url or "").strip()
    book = (source_url or "").strip()
    put = getattr(cache, "put_english_chapter_titles", None)
    getter = getattr(cache, "get_english_chapter_titles", None)
    if not shown or not chapter_url or not book or not callable(put):
        return
    rows = []
    if callable(getter):
        try:
            rows = [row for row in (getter(book) or []) if (row.get("url") or "") != chapter_url]
        except Exception:
            rows = []
    rows.append({"url": chapter_url, "title": shown})
    try:
        put(book, rows)
    except Exception as exc:
        _cache_write_failed("save_english_chapter_title", exc)


def remember_english_chapter_titles(cache, source_url: str, chapters) -> None:
    """Save English chapter titles for one book. The site TOC is left unchanged."""
    put = getattr(cache, "put_english_chapter_titles", None)
    if not callable(put) or not (source_url or "").strip():
        return
    rows = []
    for ch in chapters or []:
        if isinstance(ch, dict):
            url = (ch.get("url") or "").strip()
            title = ch.get("title") or ""
        else:
            url = (getattr(ch, "url", None) or "").strip()
            title = getattr(ch, "title", "") or ""
        if url:
            rows.append({"url": url, "title": english_chapter_title(title)})
    if not rows:
        return
    try:
        put(source_url, rows)
    except Exception as exc:
        _cache_write_failed("remember_english_chapter_titles", exc)
