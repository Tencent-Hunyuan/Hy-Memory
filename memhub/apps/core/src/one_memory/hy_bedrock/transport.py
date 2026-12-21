"""HTTPX transport for Bedrock-backed Chat Completions clients.

Adapt before signing and before the SDK parses a reply. No AWS credential
material is included in the model ID or the serialized conversation.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx

from .bedrock_wire import Route, Stream


def _prepare(
    request: httpx.Request, base: str, iam: bool
) -> tuple[httpx.Request, Route | None, bool]:
    urls = {base + "/chat/completions", base + "/responses", base + "/models"}
    if str(request.url) not in urls or request.headers["host"] != request.url.host:
        raise ValueError("Bedrock request left its configured endpoint")

    token = None
    if not iam:
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not token:
            raise ValueError("Missing Bedrock API key")

    if request.method == "GET" and request.url.path.endswith("/models"):
        route = Route(base, "catalog")
        if route.service != "bedrock-mantle":
            raise ValueError("Bedrock Runtime has no OpenAI model catalog")
        url = f"{route.origin}/v1/models"
        data = b""
        headers = route.headers(token, False)
        stream = passthrough = True
    else:
        original = json.loads(request.content)
        route = Route(base, original["model"])
        stream = bool(original.get("stream"))
        passthrough = request.url.path.endswith("/responses")
        if passthrough:
            if route.api not in {"chat", "responses"} or original["model"].startswith("chat/"):
                raise ValueError("Conflicting Bedrock API and Responses endpoint")
            route = Route(base, "responses/" + route.model)
            payload = {**original, "model": route.model, "store": False}
        else:
            payload = route.payload(original)
        url = route.url(stream)
        headers = route.headers(token, stream)
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()

    headers["Accept-Encoding"] = "identity"
    if iam:
        try:
            from botocore.auth import SigV4Auth
            from botocore.awsrequest import AWSRequest
            from botocore.exceptions import BotoCoreError
            from botocore.session import get_session
        except ImportError as exc:
            raise httpx.ConnectError(
                "Install the bedrock extra for SigV4", request=request
            ) from exc
        try:
            credentials = get_session().get_credentials()
            if credentials is None:
                raise httpx.ConnectError("Missing AWS credentials for Bedrock", request=request)
            frozen = credentials.get_frozen_credentials()
        except BotoCoreError as exc:
            raise httpx.ConnectError("AWS credentials unavailable", request=request) from exc
        aws = AWSRequest(method=request.method, url=url, data=data, headers=headers)
        SigV4Auth(frozen, route.service, route.region).add_auth(aws)
        headers.update(aws.headers.items())
    aws_request = httpx.Request(
        request.method, url, headers=headers, content=data, extensions=request.extensions
    )
    return aws_request, None if passthrough else route, stream


class _AsyncEvents(httpx.AsyncByteStream):
    def __init__(self, response: httpx.Response, route: Route) -> None:
        self.response = response
        self.decoder = Stream(route)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for data in self.response.aiter_bytes():
            for event in self.decoder.feed(data):
                yield event
        yield self.decoder.end()

    async def aclose(self) -> None:
        await self.response.aclose()


class AsyncBedrockTransport(httpx.AsyncBaseTransport):
    def __init__(
        self, base: str, *, iam: bool, inner: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.base = base.rstrip("/")
        self.iam = iam
        self.inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        if self.iam:
            prepared, route, stream = await asyncio.to_thread(_prepare, request, self.base, True)
        else:
            prepared, route, stream = _prepare(request, self.base, False)
        response = await self.inner.handle_async_request(prepared)
        if not response.is_success or route is None:
            return response
        if stream:
            return httpx.Response(
                response.status_code,
                headers={"Content-Type": "text/event-stream"},
                stream=_AsyncEvents(response, route),
            )
        await response.aread()
        data = response.json()
        if data.get("error"):
            return response
        return httpx.Response(response.status_code, json=route.completion(data))

    async def aclose(self) -> None:
        await self.inner.aclose()
