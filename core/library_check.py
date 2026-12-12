# Author: joelsnl and Anthropic Claude
"""
Library “are there new chapters?” checks.

Check fetches TOC only (never chapter bodies, covers, or translation).
A TOC snapshot younger than TOC_FRESH_SECONDS is reused so a second
Check seconds later does not hammer the site. Different hosts may run
in parallel; the same host reuses one HTTP session and honors
request_delay.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from core.library import LibraryEntry, new_chapters_since
from core.parser import Chapter, get_parser_for_url
from core.download_runner import DownloadCancelled
from core.utils import run_isolated_stream, run_with_deadline

# Skip a network TOC fetch when we just checked this novel (seconds, not hours).
TOC_FRESH_SECONDS = 90.0
# Cap parallel host groups so we do not open dozens of sessions at once.
MAX_HOST_WORKERS = 8
# Library Check can fail closed faster than a chapter download.
CHECK_TIMEOUT = (4, 10)
CHECK_RETRIES = 2
# A legitimate check (CHECK_RETRIES attempts, CHECK_TIMEOUT each, plus pagination
# hops) finishes well under this. A client-side bug that bypasses CHECK_TIMEOUT
# (curl_cffi not honoring it, a slow-loris host) must not hang the task slot, and
# every other novel waiting on it, forever.
TOC_FETCH_DEADLINE = 90.0


def host_key(url: str) -> str:
    """Registrable host for session reuse / delay (www. stripped)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        host = (urlparse(raw if "://" in raw else f"https://{raw}").hostname or "")
    except Exception:
        return ""
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def chapters_from_toc_rows(rows: Optional[Sequence[Any]]) -> List[Chapter]:
    """Turn cache TOC dicts or Chapter-like objects into Chapter list."""
    out: List[Chapter] = []
    for i, item in enumerate(rows or []):
        if isinstance(item, dict):
            url = (item.get("url") or "").strip()
            title = item.get("title") or ""
        else:
            url = (getattr(item, "url", None) or "").strip()
            title = getattr(item, "title", "") or ""
        if not url:
            continue
        out.append(Chapter(title=title, url=url, index=i))
    return out


def status_for_chapters(entry: LibraryEntry, chapters: Sequence[Any]) -> dict:
    """Badge dict for one library row (no network)."""
    new_only, _ = new_chapters_since(
        chapters, entry.last_chapter_url, entry.chapter_count
    )
    if new_only:
        return {
            "state": "update",
            "new_count": len(new_only),
            "total": len(chapters),
            "error": "",
            "cover_refreshed": False,
            "from_cache": False,
        }
    return {
        "state": "current",
        "new_count": 0,
        "total": len(chapters),
        "error": "",
        "cover_refreshed": False,
        "from_cache": False,
    }


def error_status(message: str) -> dict:
    return {
        "state": "error",
        "new_count": 0,
        "total": 0,
        "error": message or "Failed",
        "cover_refreshed": False,
        "from_cache": False,
    }


def cached_toc_if_fresh(
    cache,
    source_url: str,
    *,
    now: Optional[float] = None,
    max_age: float = TOC_FRESH_SECONDS,
) -> Optional[List[Chapter]]:
    """Return Chapter list from a still-fresh TOC snapshot, or None."""
    if cache is None or not source_url:
        return None
    getter = getattr(cache, "get_chapter_list_meta", None)
    if not callable(getter):
        rows = cache.get_chapter_list(source_url)
        if not rows:
            return None
        return chapters_from_toc_rows(rows)
    meta = getter(source_url)
    if not meta:
        return None
    rows, fetched_at = meta
    try:
        age = (time.time() if now is None else float(now)) - float(fetched_at or 0)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > float(max_age):
        return None
    chapters = chapters_from_toc_rows(rows)
    return chapters or None


def fetch_toc_chapters(
    parser,
    url: str,
    *,
    until_url: str = "",
    until_count: int = 0,
) -> List[Chapter]:
    """TOC only — never get_novel_info / fetch_info_and_chapters / bodies."""
    if hasattr(parser, "_toc_incomplete"):
        parser._toc_incomplete = False
    probe = getattr(parser, "get_chapter_list_for_check", None)
    if callable(probe):
        chapters = probe(
            url, until_url=until_url or "", until_count=int(until_count or 0)
        )
    else:
        chapters = parser.get_chapter_list(url)
    if not chapters:
        raise ValueError("No chapters found")
    return list(chapters)


def _iter_check_jobs(
    jobs: Sequence[Tuple[str, str, int]],
    get_parser: Callable[[str], Any],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
):
    """Shared sequencing for a batch of TOC-check jobs: one parser per host
    (built here, never shared across a process boundary — each caller
    builds its own, see prefetch_host_group), honoring request_delay
    between same-host requests. Yields (url, parser_or_None, until_url,
    until_count) for each job in order. ``sleep``/``clock`` are for tests
    (see _prefetch_in_process); the real subprocess path always uses
    wall-clock time.
    """
    parsers_by_host: Dict[str, Any] = {}
    next_ok: Dict[str, float] = {}
    for url, until_url, until_count in jobs:
        host = host_key(url)
        if host not in parsers_by_host:
            parser = get_parser(url)
            if parser is not None:
                parser.request_timeout = CHECK_TIMEOUT
                parser.fetch_retries = CHECK_RETRIES
                parser._check_fetch = True
            parsers_by_host[host] = parser
        parser = parsers_by_host[host]
        if parser is not None:
            delay = float(getattr(parser, "request_delay", 0) or 0)
            if delay > 0:
                wait = next_ok.get(host, 0.0) - clock()
                if wait > 0:
                    sleep(wait)
        yield url, parser, until_url, until_count
        if parser is not None:
            delay = float(getattr(parser, "request_delay", 0) or 0)
            if delay > 0:
                next_ok[host] = clock() + delay


def _check_batch_worker(jobs: Sequence[Tuple[str, str, int]], conn) -> None:
    """Runs a whole host group's TOC checks in one process (see
    core.utils.run_isolated_stream and prefetch_host_group below).

    Builds its own fresh parsers — never the parent's, which would mean
    pickling a live curl_cffi session across the process boundary — and
    sends one ("entry", url, "ok"/"error", payload) message per book, in
    order, then ("done",). A stuck call in here (a client-side timeout bug,
    or one wedged in C code that never releases the GIL) can always be
    killed outright from the parent, unlike an abandoned thread sharing the
    parent's own process and GIL — confirmed live: a real wedged call could
    not be interrupted from another thread in the same process either.
    """
    try:
        import parsers  # noqa: F401 - registers the site parsers in this fresh process

        for url, parser, until_url, until_count in _iter_check_jobs(jobs, get_parser_for_url):
            if parser is None:
                conn.send(("entry", url, "error", "Unsupported site"))
                continue
            try:
                chapters = fetch_toc_chapters(parser, url, until_url=until_url, until_count=until_count)
                incomplete = bool(getattr(parser, "_toc_incomplete", False))
                conn.send(("entry", url, "ok", (chapters, incomplete)))
            except Exception as e:
                conn.send(("entry", url, "error", str(e) or e.__class__.__name__))
        conn.send(("done",))
    except BaseException as e:
        try:
            conn.send(("fatal", str(e) or e.__class__.__name__))
        except Exception:
            pass
    finally:
        conn.close()


def prefetch_host_group(
    entries: Sequence[LibraryEntry],
    get_parser: Callable[[str], Any] = get_parser_for_url,
    *,
    fetch_deadline: float = TOC_FETCH_DEADLINE,
    should_abandon: Optional[Callable[[], bool]] = None,
    run_isolated: Optional[Callable[..., Any]] = None,
    on_result: Optional[Callable[[str, str, Any], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Fetch TOCs for a whole host group's entries in a single process.

    Two things were each tried and disproved live on this project's reference
    device (a Raspberry Pi Zero 2 W, 415 MB RAM): spawning one process per book
    is itself too heavy under memory pressure (a spawn can block in an
    uninterruptible kernel wait that nothing in userspace can reach), and a
    thread-based deadline cannot interrupt a real network call that wedges the
    GIL in native code (confirmed: a 90s deadline never fired because the
    deadline-polling thread itself could not get the GIL back). One process for
    a whole host group's batch keeps real killability while spawning once per
    group, not once per book.

    ``on_result(url, state, payload)`` is called once per entry, in order, as
    results stream back — state "ok" with payload (chapters, incomplete), or
    "error" with a message. An entry never reached (should_abandon fired, or
    the worker was killed) simply never gets a call.
    """
    jobs = [(e.source_url, e.last_chapter_url, e.chapter_count) for e in entries]

    def handle(msg) -> None:
        if msg[0] == "entry" and on_result is not None:
            _, url, state, payload = msg
            on_result(url, state, payload)

    if run_isolated is not None:
        run_isolated(
            jobs, get_parser, handle, deadline=fetch_deadline, should_abandon=should_abandon,
            sleep=sleep, clock=clock,
        )
        return
    run_isolated_stream(
        _check_batch_worker, (jobs,), on_message=handle,
        deadline=fetch_deadline, should_abandon=should_abandon,
    )


def _prefetch_in_process(
    jobs: Sequence[Tuple[str, str, int]],
    get_parser: Callable[[str], Any],
    send: Callable[[tuple], None],
    *,
    deadline: float,
    should_abandon: Optional[Callable[[], bool]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Test-injection seam for prefetch_host_group's ``run_isolated``: the
    same sequencing, in this process, using the test's own fake get_parser.
    Each fetch runs under run_with_deadline so should_abandon can still
    interrupt a cooperative fake "stuck" call in tests (a real wedged C call
    cannot be, which is exactly why production spawns a subprocess instead).
    """
    for url, parser, until_url, until_count in _iter_check_jobs(jobs, get_parser, sleep=sleep, clock=clock):
        if should_abandon is not None and should_abandon():
            break
        if parser is None:
            send(("entry", url, "error", "Unsupported site"))
            continue
        try:
            chapters = run_with_deadline(
                fetch_toc_chapters, parser, url,
                until_url=until_url, until_count=until_count,
                deadline=deadline, should_abandon=should_abandon,
            )
            incomplete = bool(getattr(parser, "_toc_incomplete", False))
            send(("entry", url, "ok", (chapters, incomplete)))
        except Exception as e:
            send(("entry", url, "error", str(e) or e.__class__.__name__))
    send(("done",))


class HostSessionPool:
    """One parser (HTTP session) per host; serialize + delay on that host."""

    def __init__(
        self,
        get_parser: Callable[[str], Any] = get_parser_for_url,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        check_mode: bool = True,
    ):
        self._get_parser = get_parser
        self._sleep = sleep
        self._clock = clock
        self._check_mode = bool(check_mode)
        self._lock = threading.Lock()
        self._parsers: Dict[str, Any] = {}
        self._host_locks: Dict[str, threading.Lock] = {}
        self._next_ok: Dict[str, float] = {}

    def _configure_parser(self, parser) -> None:
        if not self._check_mode or parser is None:
            return
        parser.request_timeout = CHECK_TIMEOUT
        parser.fetch_retries = CHECK_RETRIES
        parser._check_fetch = True

    def host_lock(self, host: str) -> threading.Lock:
        with self._lock:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[host] = lock
            return lock

    def parser_for(self, url: str):
        host = host_key(url)
        with self._lock:
            parser = self._parsers.get(host)
            if parser is None:
                parser = self._get_parser(url)
                self._configure_parser(parser)
                self._parsers[host] = parser
            return parser

    def wait_turn(self, url: str, parser) -> None:
        """Sleep only the remaining per-host delay (not a fixed extra pause)."""
        host = host_key(url)
        delay = float(getattr(parser, "request_delay", 0) or 0)
        if delay <= 0:
            return
        with self._lock:
            ready_at = self._next_ok.get(host, 0.0)
        wait = ready_at - self._clock()
        if wait > 0:
            self._sleep(wait)

    def mark_request(self, url: str, parser) -> None:
        host = host_key(url)
        delay = float(getattr(parser, "request_delay", 0) or 0)
        with self._lock:
            self._next_ok[host] = self._clock() + max(0.0, delay)

    def fetch_toc(
        self, url: str, *, until_url: str, until_count: int, deadline: float,
        should_abandon: Optional[Callable[[], bool]] = None,
    ) -> Tuple[list, bool]:
        """The TOC fetch itself, bounded by ``deadline``. Returns (chapters, incomplete).

        Thread-based (run_with_deadline), not a subprocess: this pool's single-
        entry path (check_library_entry) is exercised directly by tests and
        anything that only needs one book. run_library_check's real batch
        orchestration never calls this — it uses prefetch_host_group instead,
        which really does need process isolation (a thread-based deadline
        cannot interrupt a real network call that wedges the GIL; confirmed
        live) without spawning once per book (also confirmed too heavy for
        this project's reference Pi under memory pressure).
        """
        parser = self.parser_for(url)
        chapters = run_with_deadline(
            fetch_toc_chapters, parser, url,
            until_url=until_url, until_count=until_count,
            deadline=deadline, should_abandon=should_abandon,
        )
        return chapters, bool(getattr(parser, "_toc_incomplete", False))


def _finish_check_result(entry: LibraryEntry, cache, state: str, payload: Any) -> dict:
    """Turn one entry's fetch outcome into a status dict, writing the TOC
    cache on success. Shared by check_library_entry's direct single-entry
    path and prefetch_host_group's batch results.
    """
    if state != "ok":
        return error_status(str(payload))
    chapters, incomplete = payload
    if cache is not None and not incomplete:
        try:
            cache.put_chapter_list(entry.source_url, chapters)
        except Exception:
            pass
    return status_for_chapters(entry, chapters)


def check_library_entry(
    entry: LibraryEntry,
    cache,
    pool: HostSessionPool,
    *,
    force: bool = False,
    now: Optional[float] = None,
    max_age: float = TOC_FRESH_SECONDS,
    fetch_deadline: float = TOC_FETCH_DEADLINE,
    should_abandon: Optional[Callable[[], bool]] = None,
) -> dict:
    """Check one novel directly: fresh TOC cache, or one live (non-batched)
    network fetch. Exercised by tests and anything that only needs a single
    entry; run_library_check's real orchestration batches every entry on the
    same host into one process instead (see prefetch_host_group) and never
    calls this for its network path.
    """
    url = (entry.source_url or "").strip()
    if not url:
        return error_status("Missing URL")
    if not force:
        cached = cached_toc_if_fresh(cache, url, now=now, max_age=max_age)
        if cached is not None:
            st = status_for_chapters(entry, cached)
            st["from_cache"] = True
            return st
    host = host_key(url)
    with pool.host_lock(host):
        parser = pool.parser_for(url)
        if parser is None:
            return error_status("Unsupported site")
        pool.wait_turn(url, parser)
        try:
            chapters, incomplete = pool.fetch_toc(
                url,
                until_url=entry.last_chapter_url,
                until_count=entry.chapter_count,
                deadline=fetch_deadline,
                should_abandon=should_abandon,
            )
        except Exception as e:
            # The lock is released on the way out even on a timeout: the
            # worker (an abandoned thread, or a killed subprocess) may still
            # be the last thing to touch this host's state, but holding the
            # lock forever would also freeze every other novel on this host,
            # which is worse.
            pool.mark_request(url, parser)
            return error_status(str(e))
        pool.mark_request(url, parser)
    return _finish_check_result(entry, cache, "ok", (chapters, incomplete))


def run_library_check(
    entries: Sequence[LibraryEntry],
    cache,
    *,
    force: bool = False,
    now: Optional[float] = None,
    max_age: float = TOC_FRESH_SECONDS,
    get_parser: Callable[[str], Any] = get_parser_for_url,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    on_entry: Optional[Callable[[str, dict], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_workers: int = MAX_HOST_WORKERS,
    fetch_deadline: float = TOC_FETCH_DEADLINE,
    should_abandon: Optional[Callable[[], bool]] = None,
    run_isolated: Optional[Callable[..., Any]] = None,
) -> Tuple[int, int]:
    """
    Check every library entry. Returns (novels_with_updates, total).

    Different hosts run concurrently (capped). Every entry on the same host
    that needs a network fetch (not served from a fresh TOC cache) is batched
    into a single process via prefetch_host_group, so a whole host's share of
    a Check spawns once, not once per book. ``should_abandon``, if given, is
    checked before a batch starts and bounds the gap between results once
    it is running, so Cancel stops the whole batch quickly rather than
    waiting out the rest of ``fetch_deadline`` for whichever book was stuck.
    """
    # Shelved books were put away on purpose: never spend requests on them.
    items = [e for e in (entries or []) if not getattr(e, "shelved_at", 0)]
    total = len(items)
    if total == 0:
        return 0, 0

    progress_lock = threading.Lock()
    started = 0
    t0 = time.perf_counter()
    with_updates = 0

    def emit_progress(entry: LibraryEntry) -> None:
        nonlocal started
        title = entry.translated_title or entry.title or entry.source_url or ""
        with progress_lock:
            started += 1
            n = started
        if on_progress:
            on_progress(n, total, title)

    by_host: Dict[str, List[LibraryEntry]] = defaultdict(list)
    for entry in items:
        by_host[host_key(entry.source_url) or "_"].append(entry)

    groups = list(by_host.values())
    workers = max(1, min(int(max_workers or 1), len(groups)))
    print(
        f"Library check: {total} novel(s) across {len(groups)} host(s) "
        f"({workers} parallel host group(s))"
    )

    def run_group(group: List[LibraryEntry]) -> List[dict]:
        results: List[dict] = []
        needs_fetch: List[LibraryEntry] = []
        by_url: Dict[str, LibraryEntry] = {}
        for entry in group:
            if should_abandon is not None and should_abandon():
                return results
            url = (entry.source_url or "").strip()
            if not url:
                emit_progress(entry)
                st = error_status("Missing URL")
                if on_entry:
                    on_entry(entry.source_url, st)
                results.append(st)
                continue
            if not force:
                cached = cached_toc_if_fresh(cache, url, now=now, max_age=max_age)
                if cached is not None:
                    emit_progress(entry)
                    st = status_for_chapters(entry, cached)
                    st["from_cache"] = True
                    if on_entry:
                        on_entry(url, st)
                    results.append(st)
                    continue
            needs_fetch.append(entry)
            by_url[url] = entry

        if not needs_fetch or (should_abandon is not None and should_abandon()):
            return results

        def handle_result(url: str, state: str, payload: Any) -> None:
            entry = by_url.get(url)
            if entry is None:
                return
            emit_progress(entry)
            st = _finish_check_result(entry, cache, state, payload)
            if on_entry:
                on_entry(url, st)
            results.append(st)

        try:
            prefetch_host_group(
                needs_fetch, get_parser, fetch_deadline=fetch_deadline,
                should_abandon=should_abandon, run_isolated=run_isolated,
                on_result=handle_result, sleep=sleep, clock=clock,
            )
        except TimeoutError as e:
            # run_isolated_stream raises TimeoutError whether the batch was
            # abandoned (should_abandon fired) or genuinely timed out; tell
            # them apart the same way core.tasks does for single-book Update,
            # so Cancel ends the task as "cancelled", not "error: Timed out
            # after 90s" (confirmed live: that message was confusing after a
            # successful, prompt Cancel).
            if should_abandon is not None and should_abandon():
                raise DownloadCancelled() from e
            raise
        return results

    if workers == 1:
        results = []
        for group in groups:
            results.extend(run_group(group))
    else:
        results = []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(run_group, group) for group in groups]
            for fut in as_completed(futs):
                results.extend(fut.result())

    with_updates = sum(1 for st in results if st.get("state") == "update")
    elapsed = time.perf_counter() - t0
    print(
        f"Library check done: {with_updates}/{total} have new chapters "
        f"({elapsed:.1f}s)"
    )
    return with_updates, total
