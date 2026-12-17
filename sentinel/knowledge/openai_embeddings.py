"""OpenAI event embedding provider."""

from __future__ import annotations

import httpx
from pydantic import BaseModel, ValidationError

from sentinel.knowledge.search import EMBEDDING_DIMENSIONS
from sentinel_core.exceptions.base import IntelligenceError


class _Embedding(BaseModel):
    embedding: list[float]


class _Response(BaseModel):
    data: list[_Embedding]


class OpenAIEmbeddings:
    """Produce event and query vectors in the configured OpenAI model's space."""

    def __init__(self, client: httpx.AsyncClient, *, api_key: str, model: str) -> None:
        """Bind credentials and a model that supports the knowledge vector size."""
        self._client = client
        self._api_key = api_key
        self.model = model

    async def embed(self, text: str) -> list[float]:
        """Return an embedding without exposing credentials or provider payloads on errors."""
        try:
            response = await self._client.post(
                "https://api.openai.com/v1/embeddings",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"model": self.model, "input": text, "dimensions": EMBEDDING_DIMENSIONS},
            )
        except httpx.RequestError as exc:
            raise IntelligenceError("Unable to reach the OpenAI embedding endpoint.") from exc
        if not response.is_success:
            raise IntelligenceError(f"OpenAI embeddings returned HTTP {response.status_code}.")
        try:
            parsed = _Response.model_validate_json(response.content)
        except ValidationError as exc:
            raise IntelligenceError("OpenAI did not return an embedding.") from exc
        if len(parsed.data) != 1:
            raise IntelligenceError("OpenAI did not return exactly one embedding.")
        return parsed.data[0].embedding
