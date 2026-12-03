from pathlib import Path
from urllib.parse import urlparse

from app.config import settings

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def resolve_approved_path(relative_path: str) -> Path:
    candidate = Path(relative_path)
    if candidate.is_absolute():
        raise ValueError("Use a path relative to an approved workspace root.")
    if any(part == ".." for part in candidate.parts):
        raise ValueError("Parent-directory traversal is not allowed.")

    first_valid: Path | None = None
    for root in settings.roots():
        resolved = (root / candidate).resolve()
        if resolved == root or root in resolved.parents:
            if resolved.exists():
                return resolved
            if first_valid is None:
                first_valid = resolved

    if first_valid is not None:
        return first_valid
    raise ValueError("Path is outside configured workspace roots.")


def ensure_ollama_loopback(url: str | None = None) -> None:
    target = (url if url is not None else settings.ollama_url).strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https"):
        raise RuntimeError("OLLAMA_URL must use http or https on a loopback address.")
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        raise RuntimeError(
            f"Refusing non-loopback OLLAMA_URL host '{hostname or target}'. "
            "Ensemble Copilot is strictly local-only (127.0.0.1, localhost, or ::1)."
        )


def ensure_loopback() -> None:
    if settings.host.lower() not in _LOOPBACK_HOSTS:
        raise RuntimeError("This service must bind to loopback only.")
    ensure_ollama_loopback(settings.ollama_url)
