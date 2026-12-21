"""Bedrock regional request formats, independent of the HTTP client.

The caller supplies Chat Completions history and receives the same shape
for every AWS API. Only the first, recognized API prefix is removed.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from .stream import Stream as Stream
from .stream import split_reasoning

_APIS = {"invoke", "converse", "chat", "responses", "messages"}
_REGION = r"[a-z]{2}(?:-[a-z0-9]+)+-\d+"


class Route:
    """An AWS origin, one API, and the full model or profile identifier."""

    def __init__(self, base: str, model: str):
        self.base = base.rstrip("/")
        runtime = re.fullmatch(
            rf"https://bedrock-runtime\.({_REGION})\.amazonaws\.com/openai/v1",
            self.base,
        )
        mantle = re.fullmatch(
            rf"https://bedrock-mantle\.({_REGION})\.api\.aws/(?:openai/)?v1", self.base
        )
        match = runtime or mantle
        if not match:
            raise ValueError("Expected a regional Bedrock Runtime or Mantle address")
        self.region = match[1]
        self.service = "bedrock-mantle" if mantle else "bedrock"
        self.origin = "https://" + self.base.split("/")[2]
        prefix, sep, rest = model.partition("/")
        self.api, self.model = (prefix, rest) if sep and prefix in _APIS else ("chat", model)
        if not self.model.strip() or self.model in {".", ".."}:
            raise ValueError("Enter a Bedrock model ID")
        if mantle and self.api in {"invoke", "converse"}:
            raise ValueError("InvokeModel and Converse require Bedrock Runtime")
        if runtime and self.api == "responses" and self.model.startswith("openai.gpt-oss-"):
            raise ValueError("GPT-OSS requires Chat Completions on Bedrock Runtime")
        self.nova = False
        if self.api == "invoke":
            target = re.fullmatch(
                r"(?:arn:[^:]+:bedrock:[^:]+:\d*:(?:foundation-model|inference-profile)/)?"
                r"(?:[a-z-]+\.)?(anthropic\.claude|amazon\.nova)-[\w.:-]+",
                self.model,
            )
            if not target:
                raise ValueError(
                    "Invoke requires a Claude or Nova ID. Use Converse for opaque profiles."
                )
            self.nova = target[1] == "amazon.nova"

    def url(self, stream: bool) -> str:
        if self.api == "messages":
            return f"{self.origin}/anthropic/v1/messages"
        if self.api in {"invoke", "converse"}:
            if self.api == "invoke":
                action = "invoke-with-response-stream" if stream else "invoke"
            else:
                action = "converse-stream" if stream else "converse"
            return f"{self.origin}/model/{quote(self.model, safe='')}/{action}"
        base = self.base
        # Mantle uses /v1 for GPT-OSS and /openai/v1 for hosted GPT.
        if self.service == "bedrock-mantle":
            if self.model.startswith("openai.gpt-oss-"):
                base = f"{self.origin}/v1"
            elif re.match(r"^openai\.gpt-(?:[56](?:[.-]|$)|daybreak-)", self.model):
                base = f"{self.origin}/openai/v1"
        return f"{base}/" + ("responses" if self.api == "responses" else "chat/completions")

    def headers(self, token: str | None, stream: bool) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if stream:
            headers["Accept"] = (
                "application/vnd.amazon.eventstream"
                if self.api in {"invoke", "converse"}
                else "text/event-stream"
            )
        if self.api == "messages":
            headers["anthropic-version"] = "2023-06-01"
            if token:
                headers["x-api-key"] = token
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def payload(self, chat: dict[str, Any]) -> dict[str, Any]:
        stream = bool(chat.get("stream"))
        for message in chat["messages"]:
            calls = message.get("tool_calls") or []
            if calls:
                _validate_calls(calls)
                for index, call in enumerate(calls):
                    state = call.get("bedrock_replay")
                    if state and (
                        index
                        or self.api == "chat"
                        or state["route"] != self.url(False) + "#" + self.model
                    ):
                        raise ValueError(
                            "Cannot move Bedrock reasoning between models or endpoints"
                        )
        budget = chat.get("max_completion_tokens", chat.get("max_tokens"))
        if budget is not None and budget < 1:
            raise ValueError("Bedrock requires a positive token limit")
        if self.api == "chat":
            body = {**chat, "model": self.model}
            if budget:
                body.pop("max_tokens", None)
                body["max_completion_tokens"] = budget
            return body
        if self.api == "responses":
            body = _responses(chat)
            body.update(model=self.model, stream=stream, store=False)
            if budget is not None:
                if budget < 16:
                    raise ValueError("Responses requires at least 16 output tokens")
                body["max_output_tokens"] = budget
            if chat.get("stop"):
                raise ValueError("Responses does not support stop sequences")
            for option in ("temperature", "top_p"):
                if chat.get(option) is not None:
                    body[option] = chat[option]
            if chat.get("reasoning_effort"):
                body["reasoning"] = {"effort": chat["reasoning_effort"]}
            return body

        converse = self.api == "converse" or self.nova
        body = _messages(chat, converse)
        stops = chat.get("stop")
        if isinstance(stops, str):
            stops = [stops]
        fmt = chat.get("response_format")
        if fmt and fmt.get("type") != "text":
            if fmt["type"] != "json_schema" or self.nova:
                raise ValueError("Unsupported Bedrock response_format for the selected API")
            schema = fmt["json_schema"]
            if converse:
                spec = {"name": schema["name"], "schema": json.dumps(schema["schema"])}
                if schema.get("description"):
                    spec["description"] = schema["description"]
                body["outputConfig"] = {
                    "textFormat": {"type": "json_schema", "structure": {"jsonSchema": spec}}
                }
            else:
                body["output_config"] = {
                    "format": {"type": "json_schema", "schema": schema["schema"]}
                }
        if converse:
            if self.nova:
                body["schemaVersion"] = "messages-v1"
            params = {
                "maxTokens": budget,
                "temperature": chat.get("temperature"),
                "topP": chat.get("top_p"),
                "stopSequences": stops,
            }
            limits = {k: v for k, v in params.items() if v is not None}
            if limits:
                body["inferenceConfig"] = limits
        else:
            body["max_tokens"] = budget or 4096
            for option in ("temperature", "top_p"):
                if chat.get(option) is not None:
                    body[option] = chat[option]
            if stops:
                body["stop_sequences"] = stops
            if self.api == "invoke":
                body["anthropic_version"] = "bedrock-2023-05-31"
            else:
                body.update(model=self.model, stream=stream)
        return body

    def completion(self, response: dict[str, Any]) -> dict[str, Any]:
        if self.api == "chat":
            for choice in response.get("choices", []):
                message = choice.get("message") or {}
                chat_calls = message.get("tool_calls") or []
                if chat_calls or choice.get("finish_reason"):
                    choice["finish_reason"] = _finish(choice.get("finish_reason"), chat_calls)
                text = message.get("content")
                if self.tagged and isinstance(text, str):
                    thoughts, answer = split_reasoning(text)
                    if thoughts:
                        message.setdefault("reasoning_content", "\n".join(thoughts))
                        message["content"] = answer
            return response
        if self.api == "responses":
            parts = response.get("output") or []
            reason = _response_stop(response)
        elif self.api == "converse" or self.nova:
            parts = response["output"]["message"]["content"]
            reason = response["stopReason"]
        else:
            parts = response["content"]
            reason = response["stop_reason"]
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for part in parts:
            kind = part.get("type")
            if kind == "message":
                texts.extend(
                    block.get("text") or block.get("refusal", "") for block in part["content"]
                )
            elif kind == "function_call":
                calls.append(_tool(part["call_id"], part["name"], part["arguments"]))
            elif kind == "tool_use":
                calls.append(_tool(part["id"], part["name"], json.dumps(part["input"])))
            elif "toolUse" in part:
                call = part["toolUse"]
                calls.append(_tool(call["toolUseId"], call["name"], json.dumps(call["input"])))
            elif part.get("text"):
                texts.append(part["text"])
        if (
            calls
            and self.api == "responses"
            and any(
                block.get("type") == "refusal"
                for part in parts
                if part.get("type") == "message"
                for block in part["content"]
            )
        ):
            raise ValueError("Bedrock refused a tool response")
        finish = _finish(reason, calls)
        msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts)}
        if calls:
            if any(
                p.get("type") in {"thinking", "redacted_thinking", "reasoning"}
                or "reasoningContent" in p
                for p in parts
            ):
                # The host carries the calls into the next assistant turn.
                # Keep the original block order, including opaque signatures.
                calls[0]["bedrock_replay"] = {
                    "route": self.url(False) + "#" + self.model,
                    "blocks": parts,
                    "text": msg["content"],
                }
            msg["tool_calls"] = calls
        return {
            "id": response.get("id") or "bedrock",
            "object": "chat.completion",
            "created": 0,
            "model": self.model,
            "usage": _usage(response.get("usage") or {}),
            "choices": [
                {
                    "index": 0,
                    "message": msg,
                    "finish_reason": finish,
                }
            ],
        }

    @property
    def prompted_json(self) -> bool:
        # A valid one-field GPT-OSS probe can still be followed by malformed
        # multi-field answers with response_format on the Chat route.
        return self.api != "chat" or self.model.startswith("openai.gpt-oss-")

    @property
    def tagged(self) -> bool:
        return (
            self.api == "chat"
            and self.service == "bedrock"
            and self.model.startswith("openai.gpt-oss-")
        )


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [])


def _parts(content: Any, converse: bool) -> list[dict[str, Any]]:
    if isinstance(content, str):
        content = [{"text": content}] if content else []
    parts = []
    for part in content or []:
        if "text" in part:
            parts.append(
                {"text": part["text"]} if converse else {"type": "text", "text": part["text"]}
            )
            continue
        image = part.get("image_url", {})
        url = image if isinstance(image, str) else image.get("url", "")
        media_type, sep, data = url.partition(";base64,")
        if not sep or not media_type.startswith("data:image/"):
            raise ValueError("This Bedrock API requires an inline base64 image")
        if converse:
            parts.append({"image": {"format": media_type[11:], "source": {"bytes": data}}})
        else:
            parts.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type[5:],
                        "data": data,
                    },
                }
            )
    return parts


def _messages(chat: dict[str, Any], converse: bool) -> dict[str, Any]:
    system = []
    messages: list[dict[str, Any]] = []
    for item in chat["messages"]:
        role = item["role"]
        if replay := _replay(item):
            messages.append({"role": "assistant", "content": replay})
            continue
        if role in {"system", "developer"}:
            if text := _text(item.get("content")):
                system.append(text)
            continue
        parts: list[dict[str, Any]] = _parts(item.get("content"), converse)
        if role == "tool":
            role = "user"
            call_id = item["tool_call_id"]
            if converse:
                result = [p for p in parts if "text" not in p or p["text"].strip()]
                parts = [
                    {
                        "toolResult": {
                            "toolUseId": call_id,
                            "content": result or [{"text": "(empty result)"}],
                        }
                    }
                ]
            else:
                parts = [{"type": "tool_result", "tool_use_id": call_id, "content": parts}]
        if converse and role == "assistant" and item.get("tool_calls"):
            parts = [p for p in parts if "text" not in p or p["text"].strip()]
        for call in item.get("tool_calls") or []:
            f = call["function"]
            args = f.get("arguments") or "{}"
            spec = {
                "name": f["name"],
                "input": json.loads(args) if isinstance(args, str) else args,
            }
            if converse:
                parts.append({"toolUse": {"toolUseId": call["id"], **spec}})
            else:
                parts.append({"type": "tool_use", "id": call["id"], **spec})
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(parts)
        elif parts:
            messages.append({"role": role, "content": parts})

    body: dict[str, Any] = {"messages": messages}
    if system:
        text = "\n\n".join(system)
        body["system"] = [{"text": text}] if converse else text
    tools = []
    choice = chat.get("tool_choice")
    for tool in chat.get("tools") or []:
        f = tool["function"]
        definition = {
            "name": f["name"],
            "description": f.get("description") or f["name"],
        }
        schema = f.get("parameters") or {"type": "object", "properties": {}}
        if converse:
            tools.append({"toolSpec": {**definition, "inputSchema": {"json": schema}}})
        else:
            tools.append({**definition, "input_schema": schema})
    if tools and choice != "none":
        target: dict[str, Any] = body.setdefault("toolConfig", {}) if converse else body
        target["tools"] = tools
        field = "toolChoice" if converse else "tool_choice"
        if choice == "required":
            if converse:
                target[field] = {"any": {}}
            else:
                target[field] = {"type": "any"}
        if isinstance(choice, dict) and (name := choice.get("function", {}).get("name")):
            target[field] = {"tool": {"name": name}} if converse else {"type": "tool", "name": name}
    return body


def _responses(chat: dict[str, Any]) -> dict[str, Any]:
    items = []
    for m in chat["messages"]:
        role, content = m["role"], m.get("content")
        if replay := _replay(m):
            items.extend(replay)
            continue
        if isinstance(content, list):
            content = [_response_part(block) for block in content]
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": m["tool_call_id"],
                    "output": content,
                }
            )
            continue
        if content:
            items.append({"role": role, "content": content})
        for call in m.get("tool_calls") or []:
            f = call["function"]
            items.append(
                {
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": f["name"],
                    "arguments": f["arguments"],
                }
            )
    body: dict[str, Any] = {"input": items}
    if chat.get("tools"):
        body["tools"] = [
            {"type": "function", **t["function"], "strict": False} for t in chat["tools"]
        ]
        if choice := chat.get("tool_choice"):
            body["tool_choice"] = (
                {"type": "function", "name": choice["function"]["name"]}
                if isinstance(choice, dict)
                else choice
            )
    if fmt := chat.get("response_format"):
        if fmt.get("type") == "json_schema":
            fmt = {"type": "json_schema", **fmt["json_schema"]}
        body["text"] = {"format": fmt}
    return body


def _response_part(block: dict[str, Any]) -> dict[str, Any]:
    if "image_url" in block:
        image = block["image_url"]
        url = image if isinstance(image, str) else image["url"]
        if not url.startswith("data:image/") or ";base64," not in url:
            raise ValueError("Responses requires an inline base64 image")
        return {"type": "input_image", "image_url": url}
    if "text" in block:
        return {"type": "input_text", "text": block["text"]}
    raise ValueError("Unsupported Responses content block")


def _response_stop(event: dict[str, Any]) -> str:
    if event.get("status") == "completed":
        return "completed"
    if event.get("status") == "incomplete":
        return (event.get("incomplete_details") or {}).get("reason") or "length"
    raise ValueError("Bedrock Responses did not complete")


def _tool(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _replay(message: dict[str, Any]) -> list[dict[str, Any]]:
    calls = message.get("tool_calls")
    if not calls or not (state := calls[0].get("bedrock_replay")):
        return []
    blocks: list[dict[str, Any]] = state["blocks"]
    if message.get("role") != "assistant" or (message.get("content") or "") != state["text"]:
        raise ValueError("Cannot alter a signed Bedrock assistant turn")
    original = []
    for block in blocks:
        if block.get("type") == "function_call":
            original.append((block["call_id"], block["name"], json.loads(block["arguments"])))
        elif block.get("type") == "tool_use":
            original.append((block["id"], block["name"], block["input"]))
        elif "toolUse" in block:
            tool = block["toolUse"]
            original.append((tool["toolUseId"], tool["name"], tool["input"]))
    if original != [
        (c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls
    ]:
        raise ValueError("Bedrock reasoning no longer matches the original tool calls")
    return blocks


def _validate_calls(calls: list[dict[str, Any]]) -> None:
    seen: set[str] = set()
    for call in calls:
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
            raise ValueError("Missing or duplicate Bedrock tool ID")
        seen.add(call_id)
        function = call.get("function") or {}
        name = function.get("name")
        args = function.get("arguments")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Missing Bedrock tool name")
        if not isinstance(args, str) or not isinstance(json.loads(args), dict):
            raise ValueError("Bedrock tool arguments must be a JSON object")


def _finish(reason: str | None, calls: list[dict[str, Any]]) -> str:
    if calls:
        if reason not in {"tool_use", "tool_calls", "completed"}:
            raise ValueError(f"Interrupted Bedrock tool batch ({reason})")
        _validate_calls(calls)
        return "tool_calls"
    if reason in {"length", "max_tokens", "max_output_tokens", "model_context_window_exceeded"}:
        return "length"
    if reason in {"content_filter", "guardrail_intervened", "content_filtered", "refusal"}:
        return "content_filter"
    if reason in {"stop", "end_turn", "stop_sequence", "completed"}:
        return "stop"
    raise ValueError(f"Invalid Bedrock stop reason ({reason})")


def _usage(data: dict[str, Any]) -> dict[str, Any]:
    incoming = data.get("inputTokens", data.get("input_tokens", data.get("prompt_tokens", 0)))
    outgoing = data.get("outputTokens", data.get("output_tokens", data.get("completion_tokens", 0)))
    prompt = dict(data.get("input_tokens_details") or data.get("prompt_tokens_details") or {})
    completion = dict(
        data.get("output_tokens_details") or data.get("completion_tokens_details") or {}
    )
    # Converse and Claude report uncached input separately. OpenAI details
    # (including reasoning tokens) are already part of their parent totals.
    reads = data.get("cacheReadInputTokens", data.get("cache_read_input_tokens", 0))
    writes = data.get("cacheWriteInputTokens", data.get("cache_creation_input_tokens", 0))
    if reads:
        prompt["cached_tokens"] = reads
    if writes:
        prompt["cache_write_tokens"] = writes
    if data.get("reasoning_tokens"):
        completion["reasoning_tokens"] = data["reasoning_tokens"]
    total = data.get("totalTokens", data.get("total_tokens"))
    if total is None:
        incoming += reads + writes
        total = incoming + outgoing
    else:
        incoming = total - outgoing
    return {
        "prompt_tokens": incoming,
        "completion_tokens": outgoing,
        "total_tokens": total,
        "prompt_tokens_details": prompt,
        "completion_tokens_details": completion,
    }
