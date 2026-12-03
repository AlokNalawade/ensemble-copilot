import pytest

from app.agent.ollama_client import OllamaError, chat
from app.config import settings
from app.security import ensure_loopback, ensure_ollama_loopback, resolve_approved_path


def test_rejects_parent_traversal():
    with pytest.raises(ValueError):
        resolve_approved_path("../outside")


def test_rejects_absolute_path(tmp_path):
    with pytest.raises(ValueError):
        resolve_approved_path(str(tmp_path))


def test_multi_root_resolves_existing_subpath_in_second_root(tmp_path, monkeypatch):
    root_a = tmp_path / "repo_a"
    root_b = tmp_path / "repo_b"
    (root_a / "billing").mkdir(parents=True)
    (root_b / "gke").mkdir(parents=True)
    manifest = root_b / "gke" / "deploy.yaml"
    manifest.write_text("kind: Deployment\n", encoding="utf-8")

    monkeypatch.setattr(settings, "workspace_roots", f"{root_a};{root_b}")

    resolved = resolve_approved_path("gke/deploy.yaml")
    assert resolved == manifest.resolve()


@pytest.mark.parametrize(
    "good_url",
    [
        "http://127.0.0.1:11434",
        "http://localhost:11434",
        "http://[::1]:11434",
        "https://localhost:11434",
    ],
)
def test_ollama_loopback_allows_local_hosts(good_url):
    ensure_ollama_loopback(good_url)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.openai.com/v1",
        "http://192.168.1.25:11434",
        "http://127.0.0.1.evil.com:11434",
        "http://ollama.internal:11434",
        "file:///etc/passwd",
    ],
)
def test_ollama_loopback_blocks_non_local_hosts(bad_url, monkeypatch):
    with pytest.raises(RuntimeError):
        ensure_ollama_loopback(bad_url)

    monkeypatch.setattr(settings, "ollama_url", bad_url)
    with pytest.raises(RuntimeError):
        ensure_loopback()
    with pytest.raises(OllamaError):
        chat([{"role": "user", "content": "hi"}])
