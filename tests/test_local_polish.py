"""Offline tests for KEEP/REPLACE polish wiring and download guards."""

import hashlib
import zipfile

import pytest

from core.local_polish import wants_polish
from core.polish.engine import EngineError
from core.translator import should_polish_english


def test_wants_polish_skips_fluent_and_titles():
    assert wants_polish("He walked into the room and sat down by the window.") is False
    assert wants_polish("Chapter 12") is False
    assert wants_polish("Li Ming") is False
    assert wants_polish("这是中文段落内容测试") is False


def test_wants_polish_catches_grammar_and_mtl_calques():
    assert should_polish_english("She go to school every morning.") is True
    assert wants_polish("She go to school every morning.") is True
    assert wants_polish(
        "The corners of her mouth raised slightly, revealing a playful smile."
    ) is True
    assert wants_polish("Jiang Kai's eyes narrowed.") is True


def test_polish_stack_lives_in_huaepub():
    import core.polish.api as api
    import core.polish.paths as paths

    path = api.__file__.replace("\\", "/")
    assert "/core/polish/" in path
    assert "copydecode" not in path
    assert not hasattr(paths, "extra_model_dirs")
    assert api.wants_polish("Jiang Kai's eyes narrowed.") is True


class _DummyProgress:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def add_task(self, *a, **k):
        return 1

    def advance(self, *a, **k):
        pass


class _StreamResp:
    def __init__(self, payload=b"abc", status=200):
        self.status_code = status
        self.headers = {"Content-Length": str(len(payload))}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, size):
        yield self._payload

    def close(self):
        pass


def test_download_file_rejects_bad_hash(tmp_path, monkeypatch):
    from core.polish import serve

    monkeypatch.setattr(serve, "safe_http_request", lambda *a, **k: _StreamResp())
    monkeypatch.setattr(serve, "Progress", _DummyProgress)
    dest = tmp_path / "qwen2.5-3b-instruct-q4_k_m.gguf"
    with pytest.raises(EngineError, match="SHA256"):
        serve.download_file(
            "https://huggingface.co/Qwen/x.gguf",
            dest,
            expected_sha256="0" * 64,
        )
    assert not dest.exists()


def test_download_file_accepts_matching_hash(tmp_path, monkeypatch):
    from core.polish import serve

    payload = b"abc"
    monkeypatch.setattr(
        serve, "safe_http_request", lambda *a, **k: _StreamResp(payload)
    )
    monkeypatch.setattr(serve, "Progress", _DummyProgress)
    dest = tmp_path / "model.gguf"
    serve.download_file(
        "https://huggingface.co/Qwen/x.gguf",
        dest,
        expected_sha256=hashlib.sha256(payload).hexdigest(),
    )
    assert dest.read_bytes() == payload


def test_extract_rejects_zip_slip(tmp_path):
    from core.polish import serve

    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.exe", b"nope")
    with pytest.raises(ValueError):
        serve._extract(archive, tmp_path / "out")
    assert not (tmp_path / "escape.exe").exists()


def test_github_latest_release_uses_cache(tmp_path, monkeypatch):
    from core.polish import serve

    monkeypatch.setattr(serve, "cache_dir", lambda: tmp_path)
    (tmp_path / "llama.cpp-release.json").write_text(
        '{"tag_name":"cached"}', encoding="utf-8"
    )

    def boom(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(serve, "safe_http_request", boom)
    data = serve.github_latest_release()
    assert data["tag_name"] == "cached"


def _cpu_profile(ram_mb):
    from core.polish.hardware import DeviceProfile

    return DeviceProfile(name="cpu", backend="cpu", vram_mb=0, ram_mb=ram_mb, max_params_b=3.0,
                         num_ctx=2048, max_chars=700, workers=1, skip_mode="aggressive", notes=[])


def test_polish_refuses_to_start_a_model_on_a_small_machine(monkeypatch):
    """A 512 MB Pi Zero 2 W must not download a 2 GB GGUF and then run out of memory."""
    from core.polish import serve

    monkeypatch.setattr(serve, "server_running", lambda host: False)
    monkeypatch.setattr(serve, "ollama_is_up", lambda: False)
    monkeypatch.setattr(serve, "install_llama_server",
                        lambda *a, **k: pytest.fail("downloaded llama.cpp on a 512 MB machine"))
    with pytest.raises(EngineError, match="about 4 GB of RAM"):
        serve.start_llama_server(_cpu_profile(416), download=True)


def test_polish_ram_floor_lets_an_ordinary_pc_through():
    from core.polish.hardware import MIN_LOCAL_POLISH_RAM_MB, local_polish_ram_problem

    assert local_polish_ram_problem(_cpu_profile(16000)) is None
    assert local_polish_ram_problem(_cpu_profile(MIN_LOCAL_POLISH_RAM_MB)) is None
    assert "1900 MB" in local_polish_ram_problem(_cpu_profile(1900))


def test_browser_polish_install_refuses_on_a_small_machine(tmp_path, monkeypatch):
    from pathlib import Path

    from core.polish import hardware, serve
    from core.session import AppSession
    from web import books
    from web.tasks import TaskManager

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hardware, "detect_device", lambda: _cpu_profile(416))
    monkeypatch.setattr(serve, "install_llama_server",
                        lambda *a, **k: pytest.fail("downloaded llama.cpp on a 512 MB machine"))
    session = AppSession()
    try:
        manager = TaskManager(session, file_roots=lambda: [])
        task = books.start_install(manager, "polish")
        manager.wait(5)
        snap = task.snapshot()
        assert snap["state"] == "error" and "4 GB of RAM" in snap["error"]
    finally:
        session.cache.close()
