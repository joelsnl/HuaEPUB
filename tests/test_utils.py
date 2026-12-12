"""Tests for core.utils helpers."""

import os
import threading
import time

import pytest

from core.utils import (
    format_bytes, format_count, format_eta, format_ratio, plural,
    safe_filename, extract_urls, looks_like_url, run_with_deadline,
    run_isolated_with_deadline, run_isolated_stream, sanitize_runtime_env,
)


# Module-level: multiprocessing's "spawn" context pickles a target by its
# module + qualified name, so it must be importable — a closure or a function
# defined inside a test won't do.
def _ok_worker(value, conn):
    conn.send(("ok", value))
    conn.close()


def _error_worker(message, conn):
    conn.send(("error", message))
    conn.close()


def _stuck_worker(conn):
    time.sleep(10)  # simulate a hung/GIL-wedged call that never responds in time
    conn.send(("ok", "should have been abandoned first"))
    conn.close()


def _stream_worker(items, conn):
    for item in items:
        conn.send(("item", item))
    conn.send(("done",))
    conn.close()


def _stream_fatal_worker(message, conn):
    conn.send(("item", "one"))
    conn.send(("fatal", message))
    conn.close()


def _stream_many_fast_worker(count, conn):
    for i in range(count):
        time.sleep(0.05)  # faster than the test's poll_interval
        conn.send(("item", i))
    conn.send(("done",))
    conn.close()


def _stream_stuck_after_one_worker(conn):
    conn.send(("item", "one"))
    time.sleep(10)  # stuck between items, same risk the idle gap guards against
    conn.send(("item", "should have been abandoned first"))
    conn.close()


class TestRunWithDeadline:
    def test_returns_result_when_fast_enough(self):
        assert run_with_deadline(lambda: 42, deadline=5.0) == 42

    def test_reraises_the_wrapped_call_s_own_exception(self):
        def boom():
            raise ValueError("bad site")

        with pytest.raises(ValueError, match="bad site"):
            run_with_deadline(boom, deadline=5.0)

    def test_gives_up_on_a_call_that_never_returns(self):
        never_returns = threading.Event()

        def stuck():
            never_returns.wait(5)  # simulate a hung network call
            raise AssertionError("should have been abandoned first")

        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_with_deadline(stuck, deadline=0.05)
        elapsed = time.monotonic() - start
        never_returns.set()  # let the leaked worker thread finish, don't leak it past the test
        assert elapsed < 5.0

    def test_forwards_args_and_kwargs(self):
        def add(a, b, *, c=0):
            return a + b + c

        assert run_with_deadline(add, 1, 2, c=3, deadline=5.0) == 6


class TestRunIsolatedWithDeadline:
    """A separate process, not a worker thread, so a stuck call can be killed
    outright instead of merely waited out (see core.tasks._fetch_entry)."""

    def test_returns_result_when_fast_enough(self):
        assert run_isolated_with_deadline(_ok_worker, (42,), deadline=10.0) == 42

    def test_reraises_the_worker_s_own_error(self):
        with pytest.raises(Exception, match="bad site"):
            run_isolated_with_deadline(_error_worker, ("bad site",), deadline=10.0)

    def test_kills_a_worker_that_never_responds(self):
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_isolated_with_deadline(_stuck_worker, (), deadline=0.3, poll_interval=0.1)
        elapsed = time.monotonic() - start
        # Bounded by the deadline, not by the worker's own 10s sleep: proves the
        # child process actually gets killed, not just abandoned like a thread.
        assert elapsed < 5.0

    def test_cancel_ends_it_quickly_regardless_of_the_deadline(self):
        cancelled = threading.Event()

        def should_abandon():
            return cancelled.is_set()

        def cancel_soon():
            time.sleep(0.2)
            cancelled.set()

        canceller = threading.Thread(target=cancel_soon, daemon=True)
        canceller.start()

        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_isolated_with_deadline(
                _stuck_worker, (), deadline=30.0, poll_interval=0.1,
                should_abandon=should_abandon,
            )
        elapsed = time.monotonic() - start
        canceller.join(5)
        assert elapsed < 5.0  # ended on "cancel", nowhere near the 30s deadline


class TestRunIsolatedStream:
    """One process for a whole batch of items (not one per item), streaming
    results as they complete (see core.library_check.prefetch_host_group)."""

    def test_delivers_every_message_in_order(self):
        received = []
        run_isolated_stream(
            _stream_worker, (["a", "b", "c"],), on_message=received.append, deadline=10.0,
        )
        assert received == [("item", "a"), ("item", "b"), ("item", "c")]

    def test_reraises_the_worker_s_fatal_error(self):
        received = []
        with pytest.raises(Exception, match="bad site"):
            run_isolated_stream(
                _stream_fatal_worker, ("bad site",), on_message=received.append, deadline=10.0,
            )
        assert received == [("item", "one")]  # delivered before the fatal error

    def test_kills_a_worker_that_goes_quiet_between_items(self):
        received = []
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_isolated_stream(
                _stream_stuck_after_one_worker, (), on_message=received.append,
                deadline=1.0, poll_interval=0.1,
            )
        elapsed = time.monotonic() - start
        # Bounded by the idle gap, not the worker's own 10s sleep: proves the
        # child process actually gets killed, not just abandoned like a thread.
        assert elapsed < 8.0
        # The first item may or may not have arrived before the deadline,
        # depending on how long this machine takes to spawn the process; what
        # matters is that it was killed instead of waiting out the 10s sleep.
        assert received in ([], [("item", "one")])

    def test_cancel_ends_it_quickly_regardless_of_the_deadline(self):
        cancelled = threading.Event()

        def cancel_soon():
            time.sleep(0.2)
            cancelled.set()

        canceller = threading.Thread(target=cancel_soon, daemon=True)
        canceller.start()

        received = []
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_isolated_stream(
                _stream_stuck_after_one_worker, (), on_message=received.append,
                deadline=30.0, poll_interval=0.1, should_abandon=cancelled.is_set,
            )
        elapsed = time.monotonic() - start
        canceller.join(5)
        assert elapsed < 5.0  # ended on "cancel", nowhere near the 30s deadline

    def test_cancel_is_not_starved_by_a_steady_stream_of_messages(self):
        """A real bug caught live on the Pi: should_abandon was only checked
        when a poll() timed out with no message waiting. A child that keeps
        producing results faster than poll_interval (a batch going fine, not
        a stuck one) always took the "got a message" branch instead, so
        Cancel was silently ignored for as long as the batch kept moving."""
        cancelled = threading.Event()

        def cancel_soon():
            time.sleep(0.2)
            cancelled.set()

        canceller = threading.Thread(target=cancel_soon, daemon=True)
        canceller.start()

        received = []
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_isolated_stream(
                _stream_many_fast_worker, (1000,), on_message=received.append,
                deadline=30.0, poll_interval=0.1, should_abandon=cancelled.is_set,
            )
        elapsed = time.monotonic() - start
        canceller.join(5)
        # 1000 items at 0.05s apart would take ~50s if Cancel were ignored;
        # ending well before that proves should_abandon was actually checked
        # while messages kept arriving, not just when they stopped.
        assert elapsed < 10.0
        assert len(received) < 1000


class TestFormatEta:
    def test_seconds(self):
        assert format_eta(0) == "0s"
        assert format_eta(45) == "45s"

    def test_minutes(self):
        assert format_eta(60) == "1m"
        assert format_eta(200) == "3m 20s"

    def test_hours(self):
        assert format_eta(3600) == "1h"
        assert format_eta(3720) == "1h 2m"

    def test_negative_clamped(self):
        assert format_eta(-5) == "0s"


class TestNumberPresentation:
    def test_counts_and_ratios_group_thousands(self):
        assert format_count(51399) == "51,399"
        assert format_ratio(4, 20) == "4/20"
        assert format_ratio(1204, 51399) == "1,204/51,399"
        assert plural(1, "novel") == "1 novel"
        assert plural(3, "novel") == "3 novels"
        assert plural(0, "chapter") == "0 chapters"

    def test_bytes(self):
        assert format_bytes(500) == "500 B"
        assert format_bytes(2048) == "2 KB"
        assert format_bytes(5 * 1024 * 1024) == "5.0 MB"
        assert format_bytes(20 * 1024 * 1024) == "20 MB"
        assert format_bytes(3 * 1024 ** 3) == "3.00 GB"


class TestSafeFilename:
    def test_keeps_full_english_title(self):
        assert safe_filename("The Legendary Mechanic") == "The Legendary Mechanic"

    def test_strips_illegal_chars(self):
        assert ":" not in safe_filename('Foo: Bar/Baz?')
        assert safe_filename('Foo: Bar') == "Foo Bar"

    def test_empty_fallback(self):
        assert safe_filename("") == "novel"
        assert safe_filename("???") == "novel"

    def test_truncates_long(self):
        long = "A" * 200
        assert len(safe_filename(long, max_length=50)) <= 50


class TestExtractUrls:
    def test_block_of_urls(self):
        text = """
        https://twkan.com/book/1.html
        https://69shuba.com/book/2/
        not a url
        https://twkan.com/book/1.html
        """
        urls = extract_urls(text)
        assert urls == [
            "https://twkan.com/book/1.html",
            "https://69shuba.com/book/2/",
        ]

    def test_strips_trailing_punctuation(self):
        assert extract_urls("see https://example.com/book/1.html.") == [
            "https://example.com/book/1.html"
        ]

    def test_looks_like_url(self):
        assert looks_like_url("https://twkan.com/book/1.html")
        assert looks_like_url("https://a.com/1\nhttps://b.com/2")
        assert not looks_like_url("just some text without links")


class TestSanitizeRuntimeEnv:
    def test_clears_missing_ssl_cert_file(self, monkeypatch):
        monkeypatch.setenv("SSL_CERT_FILE", r"C:\Users\x\AppData\Local\Temp\_MEI123\certifi\cacert.pem")
        monkeypatch.setenv("CURL_CA_BUNDLE", r"C:\Users\x\AppData\Local\Temp\_MEI123\certifi\cacert.pem")
        cleared = sanitize_runtime_env()
        assert "SSL_CERT_FILE" in cleared
        assert "CURL_CA_BUNDLE" in cleared
        assert "SSL_CERT_FILE" not in os.environ
        assert "CURL_CA_BUNDLE" not in os.environ

    def test_keeps_existing_cert_file(self, monkeypatch, tmp_path):
        cert = tmp_path / "cacert.pem"
        cert.write_text("x")
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        cleared = sanitize_runtime_env()
        assert "SSL_CERT_FILE" not in cleared
        assert os.environ.get("SSL_CERT_FILE") == str(cert)


def test_release_memory_and_arena_cap_are_safe_anywhere():
    from core.utils import limit_malloc_arenas, release_memory

    assert isinstance(release_memory(), bool)
    assert isinstance(limit_malloc_arenas(2), bool)
