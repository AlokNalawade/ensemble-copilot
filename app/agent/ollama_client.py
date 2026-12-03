import json
import urllib.error
import urllib.request
from typing import Any

from app.config import settings
from app.security import ensure_ollama_loopback


class OllamaError(RuntimeError):
    pass


def _post_json(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        ensure_ollama_loopback(settings.ollama_url)
    except RuntimeError as exc:
        raise OllamaError(str(exc)) from exc

    request = urllib.request.Request(
        settings.ollama_url.rstrip("/") + endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=settings.ollama_timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise OllamaError(
            "Could not reach the configured local Ollama service. "
            "Check that Ollama is running and the model is installed. No cloud fallback is configured."
        ) from exc


def chat(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Call Ollama's local loopback /api/chat endpoint. No cloud fallback."""
    payload: dict[str, Any] = {
        "model": model or settings.ollama_model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": 0.2},
    }
    if tools:
        payload["tools"] = tools
    return _post_json("/api/chat", payload)


def embed_texts(texts: list[str], model: str | None = None) -> list[list[float]]:
    """Generate local embeddings via Ollama's loopback /api/embed (or /api/embeddings fallback)."""
    if not texts:
        return []
    embed_model = model or settings.ollama_embed_model

    # Try Ollama's batch /api/embed endpoint first
    try:
        resp = _post_json("/api/embed", {"model": embed_model, "input": texts})
        embeddings = resp.get("embeddings")
        if isinstance(embeddings, list) and len(embeddings) == len(texts):
            return [[float(x) for x in vec] for vec in embeddings]
    except OllamaError as first_err:
        # Only fall back to legacy /api/embeddings if /api/embed returned HTTP 404
        cause = first_err.__cause__
        if not (isinstance(cause, urllib.error.HTTPError) and cause.code == 404):
            raise

    # Legacy Ollama /api/embeddings fallback (single prompt per request)
    vectors: list[list[float]] = []
    for text in texts:
        resp = _post_json("/api/embeddings", {"model": embed_model, "prompt": text})
        vec = resp.get("embedding")
        if not isinstance(vec, list):
            raise OllamaError("Local Ollama embedding response did not contain a valid vector.")
        vectors.append([float(x) for x in vec])
    return vectors
