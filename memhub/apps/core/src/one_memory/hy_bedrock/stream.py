"""Incremental text delivery with atomic validation of each streamed tool batch."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .bedrock_wire import Route

_MAX_EVENT = 4 * 1024 * 1024


def split_reasoning(text: str) -> tuple[list[str], str]:
    """Only complete leading GPT-OSS wrappers are separate from the answer."""
    thoughts = []
    while text.lstrip().startswith("<reasoning>"):
        prefix, closed, rest = text.partition("</reasoning>")
        if not closed:
            break
        thoughts.append(prefix.split("<reasoning>", 1)[1].strip())
        text = rest.lstrip()
    return thoughts, text


class Stream:
    def __init__(self, route: Route):
        self.route = route
        self.pending = bytearray()
        self.data = bytearray()
        self.blocks: dict[int, dict[str, Any]] = {}
        self.fragments: dict[int, str] = {}
        self.closed: set[int] = set()
        self.counts: dict[str, Any] = {}
        self.reason: str | None = None
        self.response: dict[str, Any] = {}
        self.finished = False
        self.prefix: str | None = "" if route.tagged else None
        self.stripped = False
        self.frames: Any = None
        if route.api in {"invoke", "converse"}:
            from botocore.eventstream import EventStreamBuffer

            self.frames = EventStreamBuffer()

    def _events(self, data: bytes) -> Iterator[tuple[str, dict[str, Any]]]:
        if self.frames is not None:
            self.frames.add_data(data)
            for frame in self.frames:
                if frame.headers.get(":message-type") != "event":
                    raise ValueError(
                        "Bedrock stream error: " + frame.headers.get(":exception-type", "unknown")
                    )
                payload = json.loads(frame.payload)
                kind = frame.headers.get(":event-type", "")
                if self.route.api == "invoke":
                    payload = json.loads(base64.b64decode(payload["bytes"]))
                    if self.route.nova:
                        kind, payload = next(iter(payload.items()))
                yield kind, payload
            return

        for piece in data.splitlines(keepends=True):
            if len(self.pending) + len(self.data) + len(piece) > _MAX_EVENT:
                raise ValueError("Bedrock SSE event exceeds size limit")
            self.pending.extend(piece)
            if not self.pending.endswith(b"\n"):
                continue
            line = self.pending.rstrip(b"\r\n")
            self.pending.clear()
            if line.startswith(b"data:"):
                value = line[5:]
                self.data.extend(value.removeprefix(b" "))
                self.data.extend(b"\n")
            elif not line and self.data:
                value = self.data.strip()
                self.data.clear()
                if value == b"[DONE]":
                    if not self.finished:
                        raise ValueError("Bedrock stream ended before its final event")
                elif value:
                    yield "", json.loads(value)

    def _answer(self, text: str) -> str:
        if self.prefix is None:
            return text
        thoughts, self.prefix = split_reasoning(self.prefix + text)
        self.stripped = self.stripped or bool(thoughts)
        if self.stripped:
            self.prefix = self.prefix.lstrip()
        start = self.prefix.lstrip()
        if "<reasoning>".startswith(start) or start.startswith("<reasoning>"):
            return ""
        answer, self.prefix = self.prefix, None
        return answer

    def _append(self, index: int, fragment: str) -> None:
        if index in self.closed or index not in self.blocks or not isinstance(fragment, str):
            raise ValueError("Invalid Bedrock tool argument delta")
        self.fragments[index] = self.fragments.get(index, "") + fragment

    def _chat(self, event: dict[str, Any]) -> dict[str, Any]:
        if not event.get("choices"):
            return {}
        choice = event["choices"][0]
        delta = choice.get("delta") or {}
        for part in delta.pop("tool_calls", None) or []:
            index = part["index"]
            call = self.blocks.setdefault(index, {"type": "function", "function": {"name": ""}})
            if part.get("id"):
                if call.get("id") and call["id"] != part["id"]:
                    raise ValueError("Bedrock changed a tool ID mid-stream")
                call["id"] = part["id"]
            function = part.get("function") or {}
            call["function"]["name"] += function.get("name") or ""
            if "arguments" in function:
                self._append(index, function["arguments"])
        if delta.get("content"):
            delta["content"] = self._answer(delta["content"])
        if choice.get("finish_reason"):
            self.finished = True
            self.reason = choice["finish_reason"]
        return delta

    def _response_item(self, index: int, item: dict[str, Any]) -> None:
        previous = self.blocks.get(index, {})
        if previous.get("type") and previous["type"] != item["type"]:
            raise ValueError("Conflicting Responses item type")
        if item.get("type") == "function_call":
            for key in ("id", "call_id", "name"):
                if previous.get(key) and item.get(key) and previous[key] != item[key]:
                    raise ValueError("Conflicting Responses tool identity")
            args = item.get("arguments")
            if args:
                if previous.get("arguments") and previous["arguments"] != args:
                    raise ValueError("Conflicting Responses tool arguments")
                if (
                    index in self.fragments
                    and self.fragments[index]
                    and self.fragments[index] != args
                ):
                    raise ValueError("Conflicting Responses argument deltas")
        self.blocks[index] = {**previous, **item}

    def _responses(self, kind: str, event: dict[str, Any]) -> dict[str, Any]:
        index = event.get("output_index", 0)
        if kind in {"response.output_text.delta", "response.refusal.delta"}:
            if kind == "response.refusal.delta":
                self.reason = "refusal"
            return {"content": event["delta"]}
        if kind in {"response.output_item.added", "response.output_item.done"}:
            if kind == "response.output_item.added" and index in self.blocks:
                raise ValueError("Duplicate Responses item")
            self._response_item(index, event["item"])
        elif kind == "response.function_call_arguments.delta":
            self._append(index, event["delta"])
        elif kind == "response.function_call_arguments.done":
            if not isinstance(event.get("arguments"), str):
                raise ValueError("Invalid Responses arguments")
            self._response_item(index, {"type": "function_call", "arguments": event["arguments"]})
            self.closed.add(index)
        elif kind in {"response.completed", "response.incomplete"}:
            self.response = event["response"]
            if kind != "response." + self.response["status"]:
                raise ValueError("Inconsistent Responses completion status")
            for pos, item in enumerate(self.response.get("output") or []):
                self._response_item(pos, item)
            self.finished = True
        return {}

    def _native(self, kind: str, event: dict[str, Any]) -> dict[str, Any]:
        index = event.get("index", event.get("contentBlockIndex", 0))
        delta = event.get("delta") or {}
        if kind in {"contentBlockStart", "content_block_start"}:
            if index in self.blocks or index in self.closed:
                raise ValueError("Duplicate Bedrock block index")
            self.blocks[index] = event.get("content_block") or event.get("start") or {}
        elif kind in {"contentBlockStop", "content_block_stop"}:
            self.closed.add(index)
        elif kind in {"contentBlockDelta", "content_block_delta"}:
            if index in self.closed:
                raise ValueError("Delta after Bedrock block closed")
            block = self.blocks.setdefault(index, {})
            if "text" in delta:
                block["text"] = block.get("text", "") + delta["text"]
                return {"content": delta["text"]}
            if "toolUse" in delta:
                self._append(index, delta["toolUse"]["input"])
            elif "partial_json" in delta:
                self._append(index, delta["partial_json"])
            elif "reasoningContent" in delta:
                reasoning = block.setdefault("reasoningContent", {})
                for key, value in delta["reasoningContent"].items():
                    if key == "redactedContent":
                        raw = base64.b64decode(reasoning.get(key, "")) + base64.b64decode(value)
                        reasoning[key] = base64.b64encode(raw).decode()
                    else:
                        signed = reasoning.setdefault("reasoningText", {})
                        signed[key] = signed.get(key, "") + value
            elif delta.get("type") in {"thinking_delta", "signature_delta"}:
                field = delta["type"].removesuffix("_delta")
                block[field] = block.get(field, "") + delta[field]
        elif kind == "message_delta":
            self.reason = delta.get("stop_reason") or self.reason
        elif kind in {"messageStop", "message_stop"}:
            self.reason = event.get("stopReason") or self.reason
            self.finished = True
        return {}

    def _delta(self, kind: str, event: dict[str, Any]) -> dict[str, Any]:
        kind = event.get("type") or kind
        if event.get("error") or kind in {"response.failed", "error"}:
            raise ValueError("Bedrock returned an error event")
        for source in (event, event.get("message"), event.get("response")):
            if isinstance(source, dict):
                self.counts.update(source.get("usage") or {})
        if self.finished:
            if kind in {"metadata", "ping"} or (event.get("usage") and not event.get("choices")):
                return {}
            raise ValueError("Unexpected data after Bedrock stop")
        if self.route.api == "chat":
            return self._chat(event)
        if self.route.api == "responses":
            return self._responses(kind, event)
        return self._native(kind, event)

    def _complete(self) -> dict[str, Any]:
        """Use the regular decoder for stop, usage, signatures and tool validation."""
        for index, args in self.fragments.items():
            block = self.blocks[index]
            if self.route.api == "chat":
                block["function"]["arguments"] = args
            elif self.route.api == "responses":
                if block.get("type") != "function_call":
                    raise ValueError("Responses arguments without a call")
                if block.get("arguments") and args and block["arguments"] != args:
                    raise ValueError("Conflicting Responses arguments")
                block["arguments"] = block.get("arguments") or args
            else:
                tool = block.get("toolUse") or block
                if not ("toolUse" in block or block.get("type") == "tool_use"):
                    raise ValueError("Bedrock arguments without a call")
                if args:
                    parsed = json.loads(args)
                    if tool.get("input") and tool["input"] != parsed:
                        raise ValueError("Conflicting Bedrock tool input")
                    tool["input"] = parsed
        parts = [self.blocks[i] for i in sorted(self.blocks)]
        data: dict[str, Any]
        if self.route.api == "chat":
            data = {"choices": [{"message": {"tool_calls": parts}, "finish_reason": self.reason}]}
        elif self.route.api == "responses":
            if any(p.get("type") == "function_call" and not p.get("arguments") for p in parts):
                raise ValueError("Missing Responses arguments")
            if self.reason == "refusal" and any(p.get("type") == "function_call" for p in parts):
                raise ValueError("Bedrock refused a tool response")
            data = {**self.response, "output": parts}
        elif self.route.api == "converse" or self.route.nova:
            data = {"output": {"message": {"content": parts}}, "stopReason": self.reason}
        else:
            data = {"content": parts, "stop_reason": self.reason}
        data["usage"] = self.counts
        return self.route.completion(data)

    def _chunk(self, delta: dict[str, Any], reason: str | None = None) -> bytes:
        chunk: dict[str, Any] = {
            "object": "chat.completion.chunk",
            "id": "bedrock",
            "created": 0,
            "model": self.route.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        if reason and self.counts:
            chunk["usage"] = self.counts
        return b"data: " + json.dumps(chunk).encode() + b"\n\n"

    def feed(self, data: bytes) -> Iterator[bytes]:
        for kind, event in self._events(data):
            if item := self._delta(kind, event):
                yield self._chunk(item)

    def end(self) -> bytes:
        if not self.finished or self.pending.strip() or self.data:
            raise ValueError("Bedrock stream ended before its final event")
        reply = self._complete()
        if self.counts:
            self.counts = reply["usage"]
        choice = reply["choices"][0]
        pending = self._chunk({"content": self.prefix}) if self.prefix else b""
        calls = choice["message"].get("tool_calls")
        if calls:
            pending += self._chunk({"tool_calls": [dict(c, index=i) for i, c in enumerate(calls)]})
        return pending + self._chunk({}, choice["finish_reason"]) + b"data: [DONE]\n\n"
