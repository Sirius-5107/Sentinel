"""OpenAI adapter for Sentinel's text completion interface."""

from __future__ import annotations

import httpx

from sentinel_core.exceptions.base import IntelligenceError


class OpenAIProvider:
    """Request a JSON completion from a configured chat model."""

    def __init__(self, client: httpx.AsyncClient, *, api_key: str, model: str) -> None:
        """Bind the client, credentials, and model for this run."""
        self._client = client
        self._api_key = api_key
        self._model = model

    async def complete(
        self, prompt: str, *, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        """Return the provider's JSON text for domain validation."""
        response = await self._client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={
                "model": self._model,
                "messages": [{"role": "user", "content": prompt}],
                "max_completion_tokens": max_tokens,
                "temperature": temperature,
                "response_format": {"type": "json_object"},
                "store": False,
            },
        )
        if not response.is_success:
            raise IntelligenceError(f"OpenAI returned HTTP {response.status_code}.")
        try:
            choice = response.json()["choices"][0]
            content = choice["message"]["content"]
            if choice["finish_reason"] != "stop" or not isinstance(content, str):
                raise ValueError("Incomplete completion.")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise IntelligenceError("OpenAI did not return a complete JSON response.") from exc
        return content
