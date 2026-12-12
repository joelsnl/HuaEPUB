"""Small shared helpers used by the GUI and builders."""

from __future__ import annotations

import ctypes
import gc
import os
import re
import sys
import threading
from typing import List, Optional, Set
from urllib.parse import urlparse

# http(s) URLs, allowing common novel-site punctuation in paths
URL_RE = re.compile(r'https?://[^\s<>\'"\]]+', re.IGNORECASE)

# Windows-forbidden filename characters
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Env vars PyInstaller / SSL stacks may leave pointing at a dead _MEI* folder
_STALE_ENV_KEYS = (
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "PYTHONHOME",
    "PYTHONPATH",
    "_MEIPASS2",
)


def sanitize_runtime_env() -> list:
    """
    Drop inherited env that breaks TLS after a post-update relaunch.

    The update helper is spawned by the old frozen process, so it (and any
    child it Start-Processes) can inherit SSL_CERT_FILE / CURL_CA_BUNDLE
    pointing at the old `_MEI*` extract dir. Once that dir is deleted,
    curl_cffi fails with error 77 and downloads fail until a
    clean manual restart.
    """
    cleared = []
    meipass = getattr(sys, "_MEIPASS", None)
    meipass_norm = os.path.normcase(os.path.abspath(meipass)) if meipass else ""

    for key in _STALE_ENV_KEYS:
        val = os.environ.get(key)
        if not val:
            continue
        drop = False
        if key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
            if not os.path.isfile(val):
                drop = True
            elif "_MEI" in val.replace("\\", "/"):
                # Cert path from another PyInstaller extract — not ours
                if not meipass_norm or meipass_norm not in os.path.normcase(os.path.abspath(val)):
                    drop = True
        elif getattr(sys, "frozen", False):
            # Frozen apps should not keep parent PYTHON* / _MEIPASS2 leftovers
            drop = True
        if drop:
            os.environ.pop(key, None)
            cleared.append(key)
    return cleared


_M_ARENA_MAX = -8  # mallopt() option number in glibc's <malloc.h>


def _glibc():
    """The C library when it is glibc, else None (Windows, macOS, musl)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim  # noqa: B018 - raises AttributeError off glibc
        return libc
    except (OSError, AttributeError):
        return None


def limit_malloc_arenas(count: int = 2) -> bool:
    """Cap glibc's per-thread malloc arenas. Call before the worker threads start.

    By default every thread that allocates gets its own arena, and an arena is never given back
    when its thread ends. A job that runs a pool of translation workers therefore leaves
    hundreds of MB of freed-but-held memory behind: on a Raspberry Pi Zero 2 W the idle server sat
    on ~340 MB, nearly all of it in compressed swap that still takes real RAM.
    """
    libc = _glibc()
    return bool(libc and libc.mallopt(_M_ARENA_MAX, count) == 1)


def release_memory() -> bool:
    """Hand freed memory back to the OS after a big job (collect garbage, then malloc_trim)."""
    gc.collect()
    libc = _glibc()
    if libc is None:
        return False
    libc.malloc_trim(0)
    return True


def run_with_deadline(
    fn, *args, deadline: float, poll_interval: float = 1.0, should_abandon=None, **kwargs
):
    """Run ``fn`` on a worker thread and give up waiting after ``deadline`` seconds.

    A request's own HTTP timeout should end any stuck call, but a client-side bug
    (curl_cffi not honoring it, a slow-loris host trickling bytes one read at a
    time, each read under the limit) can still block the calling thread forever.
    Raises ``TimeoutError`` instead of waiting past ``deadline``; the worker thread
    is abandoned (daemon), not killed, matching the translator's stall watchdog
    (``core/translator.py``). Named ``deadline`` (not ``timeout``) so it never
    collides with a ``timeout`` keyword meant for ``fn`` itself.

    ``should_abandon``, if given, is polled every ``poll_interval`` seconds (instead
    of making one blocking ``join(deadline)``); a true return gives up right away
    rather than waiting out the rest of the deadline — e.g. so a user's Cancel
    click unsticks a hung fetch in about a second instead of up to ``deadline``.
    The caller distinguishes "cancelled" from "genuinely timed out" itself (both
    raise ``TimeoutError`` here; check whatever ``should_abandon`` tested).
    """
    box: dict = {}

    def _run() -> None:
        try:
            box["result"] = fn(*args, **kwargs)
        except BaseException as e:  # re-raised on the caller's thread
            box["error"] = e

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    if should_abandon is None:
        worker.join(deadline)
    else:
        step = max(0.01, min(poll_interval, deadline))
        waited = 0.0
        while waited < deadline:
            worker.join(step)
            if not worker.is_alive() or should_abandon():
                break
            waited += step
    if worker.is_alive():
        raise TimeoutError(f"Timed out after {deadline:.0f}s (stuck host)")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def run_isolated_with_deadline(
    target, args=(), *, deadline: float, poll_interval: float = 1.0, should_abandon=None,
):
    """Like ``run_with_deadline``, but in a separate OS process, not a worker thread.

    ``run_with_deadline``'s "abandoned daemon thread" still runs inside this same
    process: if the stuck call is wedged in C code that never releases the GIL
    (observed in practice with curl_cffi against a host that stalls instead of
    erroring — see core.tasks._fetch_entry), no other Python thread in this process
    can make progress either, this function's own polling loop included — a stuck
    fetch can keep "cancel" and even a clean process shutdown from ever completing.
    A separate process shares no GIL with this one: whatever it is doing, this
    process can always kill it outright.

    ``target`` must be a top-level, picklable callable (a module-level function, not
    a closure, lambda or bound method) — the child re-imports it by qualified name.
    It is called as ``target(*args, conn)`` and must send exactly one
    ``("ok", result)`` or ``("error", message)`` over ``conn`` before returning;
    everything sent must itself be picklable (plain strings, dataclasses of basic
    fields) — never a live session, socket or file object.
    """
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=target, args=(*args, child_conn), daemon=True)
    proc.start()
    child_conn.close()  # only the child writes to it

    step = max(0.05, min(poll_interval, deadline))
    waited = 0.0
    got = None
    try:
        while waited < deadline:
            if parent_conn.poll(step):
                try:
                    got = parent_conn.recv()
                except (EOFError, OSError):
                    got = ("error", "Worker process ended without a result")
                break
            if should_abandon is not None and should_abandon():
                break
            waited += step
    finally:
        parent_conn.close()

    if got is None:
        proc.terminate()
        proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join(5)
        raise TimeoutError(f"Timed out after {deadline:.0f}s (stuck host)")

    proc.join(5)
    if proc.is_alive():
        proc.terminate()
    status, payload = got
    if status == "error":
        raise Exception(payload)
    return payload


def run_isolated_stream(
    target, args=(), *, on_message, deadline: float, poll_interval: float = 1.0,
    should_abandon=None,
):
    """Like ``run_isolated_with_deadline``, but ``target`` streams any number of
    progress messages before a final ``("done",)`` or ``("fatal", message)``,
    instead of sending exactly one result.

    Spawning once per unit of work (see ``core.library_check.prefetch_host_group``,
    which runs a whole host group's worth of TOC checks here instead of once per
    book) keeps real process-level killability without spawning a fresh process
    per item: on a memory-constrained device, spawning itself can be the slow,
    even hanging, part under pressure, and a process spawned per item multiplies
    that risk by however many items there are.

    ``deadline`` bounds the gap between messages (it resets every time a message
    arrives), not the batch's total run time — a long batch making steady
    progress is fine; one that goes quiet for ``deadline`` seconds is killed.
    ``on_message`` is called with every message except the final ``done``/``fatal``
    marker, in the order received; it must not raise.
    """
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=target, args=(*args, child_conn), daemon=True)
    proc.start()
    child_conn.close()

    step = max(0.05, min(poll_interval, deadline))
    waited = 0.0
    done = False
    error: Optional[str] = None
    try:
        while waited < deadline:
            # Checked before every poll, not only when one times out: a
            # child streaming results faster than ``step`` could otherwise
            # keep taking the "got a message" branch below for stretches
            # long enough to delay Cancel noticeably (observed live: this
            # mattered once a batch's per-book timing happened to land close
            # to poll_interval, so a poll() timeout — and so this check —
            # came up only rarely).
            if should_abandon is not None and should_abandon():
                break
            if parent_conn.poll(step):
                try:
                    msg = parent_conn.recv()
                except (EOFError, OSError):
                    error = "Worker process ended without finishing"
                    break
                kind = msg[0]
                if kind == "done":
                    done = True
                    break
                if kind == "fatal":
                    error = msg[1] if len(msg) > 1 else "Worker process failed"
                    break
                on_message(msg)
                waited = 0.0  # still making progress: the gap resets
                continue
            waited += step
    finally:
        parent_conn.close()

    if done:
        proc.join(5)
        if proc.is_alive():
            proc.terminate()
        return
    proc.terminate()
    proc.join(5)
    if proc.is_alive():
        proc.kill()
        proc.join(5)
    if error is not None:
        raise Exception(error)
    raise TimeoutError(f"Timed out after {deadline:.0f}s (stuck host)")


_reported: Set[str] = set()
_reported_lock = threading.Lock()


def report_once(key: str, message: str) -> None:
    """Print ``message`` the first time ``key`` is seen.

    For best-effort work that must not stop the app when it fails (a cache write, saving a
    setting) but should still be visible in the log. Later failures of the same kind stay quiet,
    so a full disk does not write the same line thousands of times.
    """
    with _reported_lock:
        if key in _reported:
            return
        _reported.add(key)
    print(message)


def in_pytest() -> bool:
    """True while a pytest test is running (not merely because pytest is imported)."""
    return "pytest" in sys.modules and bool(os.environ.get("PYTEST_CURRENT_TEST"))


def format_count(n: int) -> str:
    """Grouped integer: 51399 → 51,399."""
    return f"{int(n):,}"


def format_ratio(done: int, total: int) -> str:
    """Progress pair: 4/20, or 1,204/3,000."""
    return f"{format_count(done)}/{format_count(total)}"


def plural(n: int, singular: str, plural_form: str = "") -> str:
    """'1 novel' or '3 novels'."""
    n = int(n)
    word = singular if abs(n) == 1 else (plural_form or f"{singular}s")
    return f"{format_count(n)} {word}"


def format_bytes(n: int) -> str:
    """File size for cache and download labels."""
    n = max(0, int(n))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    if n < 1024 ** 3:
        value = n / (1024 ** 2)
        return f"{value:.0f} MB" if value >= 10 else f"{value:.1f} MB"
    value = n / (1024 ** 3)
    return f"{value:.0f} GB" if value >= 10 else f"{value:.2f} GB"


def format_eta(seconds: float) -> str:
    """Duration for the progress line: 45s, 3m 20s, 1h 2m. Zero units are omitted."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        minutes, secs = divmod(seconds, 60)
        if secs == 0:
            return f"{minutes}m"
        return f"{minutes}m {secs}s"
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if minutes == 0:
        return f"{hours}h"
    return f"{hours}h {minutes}m"


def pipeline_phase(status: str) -> str:
    """The pipeline phase a status line names: polishing / writing / translating / fetching, or ''."""
    text = (status or "").lower()
    if "polish" in text:
        return "polishing"
    if "writing epub" in text or text.startswith("writing"):
        return "writing"
    if "translat" in text:
        return "translating"
    if "fetch" in text or "chapter" in text or "download" in text:
        return "fetching"
    return ""


def safe_filename(title: str, max_length: int = 120) -> str:
    """
    Build a filesystem-safe EPUB basename from a (preferably English) title.
    Keeps the full title when possible instead of shortening to First...Last.
    """
    clean = (title or "").strip()
    clean = _UNSAFE_FILENAME_RE.sub("", clean)
    # Normalize whitespace; allow letters/digits/spaces and a few separators
    clean = "".join(c for c in clean if c.isalnum() or c in " ._-()'&,+")
    clean = " ".join(clean.split()).strip(" .")
    if not clean:
        return "novel"
    if len(clean) > max_length:
        clean = clean[:max_length].rstrip(" ._-")
    return clean or "novel"


def extract_urls(text: str) -> List[str]:
    """
    Pull unique http(s) URLs out of a free-text block (one per line or inline).
    Preserves first-seen order; strips trailing punctuation commonly left by paste.
    """
    if not text:
        return []
    seen = set()
    urls: List[str] = []
    for match in URL_RE.findall(text):
        url = match.rstrip(".,;:!?)>\"]'")
        if url in seen:
            continue
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        seen.add(url)
        urls.append(url)
    return urls


def looks_like_url(text: str) -> bool:
    """True if the clipboard/text is essentially a single http(s) URL."""
    text = (text or "").strip()
    if not text or "\n" in text or " " in text:
        # Multi-line / multi-word: still OK if extract_urls finds something
        urls = extract_urls(text)
        return len(urls) >= 1 and len(text) < 2000
    return bool(URL_RE.fullmatch(text.rstrip(".,;:!?)>\"]'")))
