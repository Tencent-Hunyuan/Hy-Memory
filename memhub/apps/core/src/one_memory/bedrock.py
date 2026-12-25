"""Adapt Bedrock requests from both Core and its pinned HY SDK."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from one_memory.hy_bedrock.bedrock_wire import Route
from one_memory.hy_bedrock.transport import AsyncBedrockTransport

if TYPE_CHECKING:
    from one_memory.model_profiles import ModelProfile, ModelProfileSnapshot


def endpoint(base_url: str | None, model: str) -> Route:
    return Route(base_url or "", model)


def generation_transport(
    profile: ModelProfile | ModelProfileSnapshot,
    secret: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncBaseTransport | None:
    if profile.provider_kind != "bedrock":
        return transport
    if not secret and (profile.has_api_key or getattr(profile, "has_configured_api_key", False)):
        raise ValueError("The saved Bedrock API key is unavailable")
    route = endpoint(profile.base_url, profile.model)
    return _BedrockTransport(route.base, iam=not secret, inner=transport)


class _BedrockTransport(AsyncBedrockTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # The local Ollama embedding probe shares the client. It carries no AWS auth.
        if request.url.path == "/api/embed" and "authorization" not in request.headers:
            return await self.inner.handle_async_request(request)
        return await super().handle_async_request(request)
