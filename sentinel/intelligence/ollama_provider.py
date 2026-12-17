"""Ollama adapter for local daily brief synthesis."""

import os

import httpx

from sentinel.intelligence.synthesiser import MarketEventCandidate
from sentinel_core.exceptions.base import IntelligenceError

OLLAMA_BRIEF_GROUP_LIMIT = 6


class OllamaProvider:
    """Request a schema-constrained event from a running Ollama server."""

    def __init__(self, client: httpx.AsyncClient, *, model: str) -> None:
        """Select the model and the Ollama endpoint."""
        self._client = client
        self._model = model
        self._url = os.getenv("SENTINEL_OLLAMA_URL") or "http://127.0.0.1:11434"

    async def complete(
        self, prompt: str, *, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        """Return the local model's JSON text for Sentinel's evidence validation."""
        try:
            response = await self._client.post(
                f"{self._url.rstrip('/')}/api/chat",
                json={
                    "model": self._model,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                    "format": MarketEventCandidate.model_json_schema(),
                    "think": False,
                    "options": {"temperature": temperature, "num_predict": max_tokens},
                },
            )
        except httpx.RequestError as exc:
            raise IntelligenceError("Could not reach Ollama. Check that it is running.") from exc
        if not response.is_success:
            raise IntelligenceError(f"Ollama returned HTTP {response.status_code}.")
        try:
            result = response.json()
            content = result["message"]["content"]
            if (
                not result["done"]
                or result.get("done_reason") == "length"
                or not isinstance(content, str)
            ):
                raise ValueError("Incomplete completion.")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise IntelligenceError("Ollama did not return a complete JSON response.") from exc
        return content
