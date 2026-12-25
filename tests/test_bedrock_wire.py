"""No-network protocol checks for Bedrock text, image input, tools and streaming."""

import base64
import json
import struct
from zlib import crc32

import pytest

from hy_bedrock.bedrock_wire import Route, Stream

RUNTIME = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
MANTLE = "https://bedrock-mantle.us-east-1.api.aws/v1"


@pytest.mark.parametrize(
    "model", ["openai.gpt-5.4", "openai.gpt-6.2-astra", "openai.gpt-oss-20b"]
)
def test_mantle_selects_the_openai_path_per_model(model: str) -> None:
    prefix = MANTLE if "gpt-oss" in model else MANTLE.replace("/v1", "/openai/v1")
    for api, path in [("chat", "chat/completions"), ("responses", "responses")]:
        for base in (MANTLE, MANTLE.replace("/v1", "/openai/v1")):
            route = Route(base, f"{api}/{model}")
            assert route.url(False) == route.url(True) == f"{prefix}/{path}"


@pytest.mark.parametrize(
    ("base", "api", "suffix"),
    [
        (RUNTIME, "chat", "/chat/completions"),
        (RUNTIME, "responses", "/responses"),
        (RUNTIME, "messages", "/anthropic/v1/messages"),
        (RUNTIME, "invoke", "/invoke-with-response-stream"),
        (RUNTIME, "converse", "/converse-stream"),
        (MANTLE, "chat", "/chat/completions"),
        (MANTLE, "responses", "/responses"),
        (MANTLE, "messages", "/anthropic/v1/messages"),
    ],
)
def test_multimodal_tool_history(base, api, suffix):
    route = Route(base, f"{api}/us.anthropic.claude-haiku-4-5-20251001-v1:0")
    request = {
        "model": "unused",
        "stream": True,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": "be concise"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Where?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,YWJj"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {"name": "locate", "arguments": '{"city":"Paris"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "result"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "locate",
                    "description": "Locate a city",
                    "parameters": {"type": "object"},
                },
            }
        ],
    }
    payload = route.payload(request)
    assert route.url(True).endswith(suffix)
    for value in ["be concise", "Where?", "YWJj", "locate", "t1", "Paris", "result"]:
        assert value in json.dumps(payload)
    headers = route.headers("test-token", True)
    if api == "messages":
        assert headers["x-api-key"] == "test-token" and "Authorization" not in headers
        assert headers["anthropic-version"] == "2023-06-01"
    else:
        assert headers["Authorization"] == "Bearer test-token"
    if api == "responses":
        assert payload["store"] is False and payload["max_output_tokens"] == 120
    if api in {"converse", "invoke"}:
        assert "model" not in payload and "stream" not in payload


def test_arn_and_api_selection():
    profile = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/my-profile:0"
    assert (
        Route(RUNTIME, "converse/" + profile)
        .url(False)
        .endswith("profile%2Fmy-profile%3A0/converse")
    )
    assert (
        Route(MANTLE.replace("/v1", "/openai/v1"), "responses/model")
        .url(False)
        .endswith("/openai/v1/responses")
    )
    with pytest.raises(ValueError):
        Route(MANTLE, "invoke/anthropic.claude-haiku-4-5")
    with pytest.raises(ValueError, match="Claude or Nova"):
        Route(RUNTIME, "invoke/" + profile)
    with pytest.raises(ValueError, match="Claude or Nova"):
        Route(
            RUNTIME, "invoke/" + profile.replace("my-profile", "us.openai.gpt-oss-20b")
        )
    nova = Route(
        RUNTIME, "invoke/" + profile.replace("my-profile", "us.amazon.nova-lite-v1")
    )
    assert nova.payload({"messages": []})["schemaVersion"] == "messages-v1"
    for host in [
        "http://example.org",
        RUNTIME.replace(".amazonaws.com", ".amazonaws.com.evil.test"),
        MANTLE + "/../bad",
    ]:
        with pytest.raises(ValueError):
            Route(host, "chat/test")


def _frame(kind, payload):
    def field(k, v):
        return bytes([len(k)]) + k + b"\x07" + struct.pack(">H", len(v)) + v

    headers = field(b":message-type", b"event") + field(b":event-type", kind.encode())
    data = json.dumps(payload).encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(data), len(headers))
    message = prelude + struct.pack(">I", crc32(prelude)) + headers + data
    return message + struct.pack(">I", crc32(message))


@pytest.mark.parametrize("api", ["converse", "invoke", "messages", "responses", "chat"])
def test_stream_handles_arbitrary_network_boundaries(api):
    if api in {"converse", "invoke"}:
        pytest.importorskip("botocore")
    route = Route(RUNTIME, api + "/us.anthropic.claude-example")
    if api == "converse":
        data = _frame("contentBlockDelta", {"delta": {"text": "你好"}})
        data += _frame("messageStop", {"stopReason": "end_turn"})
    else:
        events = [
            {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "你好"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        if api == "responses":
            events = [
                {"type": "response.output_text.delta", "delta": "你好"},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 1, "output_tokens": 2},
                    },
                },
            ]
        if api == "chat":
            events = [
                {"choices": [{"delta": {"content": "你好"}, "finish_reason": "stop"}]}
            ]
        if api == "invoke":
            data = b"".join(
                _frame(
                    "chunk",
                    {"bytes": base64.b64encode(json.dumps(e).encode()).decode()},
                )
                for e in events
            )
        else:
            data = b"".join(
                b"data: " + json.dumps(e, ensure_ascii=False).encode() + b"\r\n\r\n"
                for e in events
            )
    decoder = Stream(route)
    chunks = [
        json.loads(out[6:])
        for n in range(len(data))
        for out in decoder.feed(data[n : n + 1])
    ]
    assert chunks[0]["choices"][0]["delta"]["content"] == "你好"
    assert decoder.end().endswith(b"data: [DONE]\n\n")
    with pytest.raises(ValueError, match="before its final event"):
        Stream(route).end()


def test_responses_stream_keeps_call_id_and_index():
    decoder = Stream(Route(MANTLE, "responses/example"))
    events = [
        {
            "type": "response.output_item.added",
            "item": {"type": "function_call", "name": "lookup", "call_id": "call-a"},
            "output_index": 2,
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 2,
            "delta": "{}",
        },
        {"type": "response.completed", "response": {"status": "completed"}},
    ]
    for event in events:
        assert not list(decoder.feed(f"data: {json.dumps(event)}\n\n".encode()))
    call, stop = _tool_end(decoder)
    assert call["id"] == "call-a"
    assert call["index"] == 0
    assert call["function"]["arguments"] == "{}"
    assert stop == "tool_calls"


def _tool_end(decoder):
    first, last, done = decoder.end().strip().split(b"\n\n")
    assert done == b"data: [DONE]"
    [call] = json.loads(first[6:])["choices"][0]["delta"]["tool_calls"]
    return call, json.loads(last[6:])["choices"][0]["finish_reason"]


def test_runtime_gpt_oss_reasoning_never_enters_the_answer():
    route = Route(RUNTIME, "chat/openai.gpt-oss-20b-1:0")
    value = route.completion(
        {"choices": [{"message": {"content": "<reasoning>fixture</reasoning>answer"}}]}
    )
    assert value["choices"][0]["message"]["content"] == "answer"
    decoder = Stream(route)
    chunks = []
    for text in ["<reas", "oning>fixture</reas", "oning>answer"]:
        event = {"choices": [{"delta": {"content": text}}]}
        chunks.extend(decoder.feed(f"data: {json.dumps(event)}\n\n".encode()))
    assert b"fixture" not in b"".join(chunks) and b"answer" in b"".join(chunks)


def test_token_limit_preserves_incomplete_reasoning_block():
    route = Route(RUNTIME, "chat/openai.gpt-oss-20b-1:0")
    partial = "<reasoning>partial"
    reply = route.completion({"choices": [{"message": {"content": partial}}]})
    assert reply["choices"][0]["message"] == {"content": partial}
    decoder = Stream(route)
    output = []
    for text in ["<reas", "oning>partial"]:
        event = {"choices": [{"delta": {"content": text}}]}
        output.extend(decoder.feed(f"data: {json.dumps(event)}\n\n".encode()))
    output.extend(
        decoder.feed(b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n')
    )
    output.append(decoder.end())
    assert b"".join(output).count(partial.encode()) == 1
    assert b'"finish_reason": "length"' in output[-1]


def test_runtime_gpt_oss_rejects_responses_before_dispatch():
    with pytest.raises(ValueError, match="Chat Completions"):
        Route(RUNTIME, "responses/openai.gpt-oss-20b-1:0")


@pytest.mark.parametrize("base", [RUNTIME, MANTLE])
def test_responses_controls_and_ceiling(base):
    route = Route(base, "responses/example")
    with pytest.raises(ValueError, match="at least 16"):
        route.payload({"messages": [], "max_completion_tokens": 8})
    with pytest.raises(ValueError, match="stop"):
        route.payload({"messages": [], "stop": ["x"]})
    data = route.payload(
        {
            "messages": [],
            "max_tokens": 16,
            "temperature": 0,
            "top_p": 0.7,
            "reasoning_effort": "low",
        }
    )
    assert data["max_output_tokens"] == 16 and data["temperature"] == 0
    assert data["top_p"] == 0.7 and data["reasoning"] == {"effort": "low"}


@pytest.mark.parametrize(
    "model",
    [
        "messages/example",
        "invoke/us.anthropic.claude-example",
        "converse/example",
        "invoke/us.amazon.nova-lite-v1:0",
    ],
)
def test_native_controls_and_explicit_schema(model):
    route = Route(RUNTIME, model)
    chat = {"messages": [], "temperature": 0, "top_p": 0.7, "stop": "END"}
    body = route.payload(chat)
    if route.nova or route.api == "converse":
        assert body["inferenceConfig"] == {
            "temperature": 0,
            "topP": 0.7,
            "stopSequences": ["END"],
        }
    else:
        assert (body["temperature"], body["top_p"], body["stop_sequences"]) == (
            0,
            0.7,
            ["END"],
        )
    with pytest.raises(ValueError, match="response_format"):
        route.payload({**chat, "response_format": {"type": "json_object"}})
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    chat["response_format"] = {
        "type": "json_schema",
        "json_schema": {"name": "example", "schema": schema, "strict": True},
    }
    if route.nova:
        with pytest.raises(ValueError, match="response_format"):
            route.payload(chat)
    elif route.api == "converse":
        spec = route.payload(chat)["outputConfig"]["textFormat"]["structure"][
            "jsonSchema"
        ]
        assert json.loads(spec["schema"]) == schema and spec["name"] == "example"
    else:
        assert route.payload(chat)["output_config"]["format"]["schema"] == schema


def test_responses_keeps_inline_tool_image_and_rejects_unknown_media():
    route = Route(RUNTIME, "responses/us.openai.gpt-5.4")
    data = "data:image/png;base64,YWJj"
    msg = {
        "role": "tool",
        "tool_call_id": "a",
        "content": [{"text": "first"}, {"image_url": {"url": data}}],
    }
    [item] = route.payload({"messages": [msg]})["input"]
    assert item["call_id"] == "a"
    assert item["output"] == [
        {"type": "input_text", "text": "first"},
        {"type": "input_image", "image_url": data},
    ]
    msg["content"].append({"type": "file"})
    with pytest.raises(ValueError, match="content block"):
        route.payload({"messages": [msg]})


@pytest.mark.parametrize("empty", ["", "   "])
def test_converse_keeps_call_while_omitting_blank_blocks(empty):
    route = Route(RUNTIME, "converse/example")
    call = {"id": "x", "function": {"name": "ping", "arguments": "{}"}}
    assistant, result = route.payload(
        {
            "messages": [
                {"role": "assistant", "content": "  ", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "x", "content": empty},
            ]
        }
    )["messages"]
    assert assistant["content"] == [
        {"toolUse": {"toolUseId": "x", "name": "ping", "input": {}}}
    ]
    tool = result["content"][0]["toolResult"]
    assert tool["toolUseId"] == "x" and tool["content"][0]["text"].strip()


def _sse(*events):
    return b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)


def test_repeated_reasoning_blocks_split_and_literal_tags():
    route = Route(RUNTIME, "openai.gpt-oss-20b-1:0")
    expected = '{"a":"<reasoning>literal</reasoning>"}'
    raw = "<reasoning>A</reasoning>\n <reasoning>B</reasoning>  " + expected
    msg = route.completion({"choices": [{"message": {"content": raw}}]})["choices"][0][
        "message"
    ]
    assert msg == {"reasoning_content": "A\nB", "content": expected}
    for cut in range(len(raw) + 1):
        stream = Stream(route)
        events: list[dict] = [
            {"choices": [{"delta": {"content": s}}]} for s in (raw[:cut], raw[cut:])
        ]
        events.append({"choices": [{"finish_reason": "stop"}]})
        result = [
            json.loads(chunk[6:])["choices"][0]["delta"]
            for chunk in stream.feed(_sse(*events))
        ]
        assert "".join(d.get("content", "") for d in result) == expected
        assert b'"finish_reason": "stop"' in stream.end()


def test_multiline_sse_across_reads_and_usage_after_finish():
    decoder = Stream(Route(MANTLE, "chat/example"))
    data = b': comment\r\ndata: {"choices":\r\ndata: [{"delta":{"content":"ok"},"finish_reason":"stop"}]}\r\n\r\n'
    data += (
        _sse(
            {
                "choices": [],
                "usage": {
                    "total_tokens": 9,
                    "prompt_tokens": 7,
                    "completion_tokens": 2,
                },
            }
        )
        + b"data: [DONE]\n\n"
    )
    [chunk] = [out for byte in data for out in decoder.feed(bytes([byte]))]
    assert json.loads(chunk[6:])["choices"][0]["delta"]["content"] == "ok"
    assert b'"total_tokens": 9' in decoder.end()


def test_incomplete_sse_has_a_limit(monkeypatch):
    from hy_bedrock import stream

    monkeypatch.setattr(stream, "_MAX_EVENT", 64)
    decoder = Stream(Route(MANTLE, "chat/example"))
    with pytest.raises(ValueError, match="size limit"):
        for _ in range(20):
            list(decoder.feed(b"data: 123"))


def test_chat_done_does_not_replace_finish_reason():
    decoder = Stream(Route(MANTLE, "chat/example"))
    list(decoder.feed(_sse({"choices": [{"delta": {"content": "partial"}}]})))
    with pytest.raises(ValueError, match="final event"):
        list(decoder.feed(b"data: [DONE]\n\n"))
        decoder.end()


def _converse_tool(name="lookup", key="a"):
    return {"toolUse": {"toolUseId": key, "name": name, "input": {}}}


@pytest.mark.parametrize(
    "stop",
    [
        "malformed_tool_use",
        "malformed_model_output",
        "unknown",
        "max_tokens",
        "guardrail_intervened",
        "content_filtered",
        "refusal",
        "model_context_window_exceeded",
    ],
)
def test_abnormal_tool_stop_releases_no_calls(stop):
    route = Route(RUNTIME, "converse/example")
    block = _converse_tool()
    with pytest.raises(ValueError, match="Interrupted"):
        route.completion(
            {"output": {"message": {"content": [block]}}, "stopReason": stop}
        )
    pytest.importorskip("botocore")
    decoder = Stream(route)
    frames = _frame("contentBlockStart", {"contentBlockIndex": 0, "start": block})
    frames += _frame("contentBlockStop", {"contentBlockIndex": 0})
    frames += _frame("messageStop", {"stopReason": stop})
    assert not list(decoder.feed(frames))
    with pytest.raises(ValueError, match="Interrupted"):
        decoder.end()


def test_duplicate_tool_ids_rejected_before_release():
    route = Route(RUNTIME, "converse/example")
    parts = [_converse_tool(), _converse_tool("other")]
    with pytest.raises(ValueError, match="duplicate"):
        route.completion(
            {"output": {"message": {"content": parts}}, "stopReason": "tool_use"}
        )
    pytest.importorskip("botocore")
    decoder = Stream(route)
    for i, part in enumerate(parts):
        assert not list(
            decoder.feed(
                _frame("contentBlockStart", {"contentBlockIndex": i, "start": part})
            )
        )
        assert not list(
            decoder.feed(_frame("contentBlockStop", {"contentBlockIndex": i}))
        )
    assert not list(decoder.feed(_frame("messageStop", {"stopReason": "tool_use"})))
    with pytest.raises(ValueError, match="duplicate"):
        decoder.end()


def _function(args="{}", key="a"):
    return {
        "type": "function_call",
        "name": "lookup",
        "call_id": key,
        "arguments": args,
    }


@pytest.mark.parametrize("bad", ["{", "[]", "null", "", 12])
def test_bad_last_call_rejects_entire_batch(bad):
    route = Route(MANTLE, "responses/example")
    response = {"status": "completed", "output": [_function(), _function(bad, "b")]}
    with pytest.raises(ValueError):
        route.completion(response)
    decoder = Stream(route)
    assert not list(
        decoder.feed(_sse({"type": "response.completed", "response": response}))
    )
    with pytest.raises(ValueError):
        decoder.end()


@pytest.mark.parametrize(
    "event", ["function_call_arguments.done", "output_item.done", "completed"]
)
def test_responses_final_only_tool_arguments(event):
    decoder = Stream(Route(MANTLE, "responses/example"))
    args = '{"city":"Paris"}'
    events = [
        {"type": "response.output_item.added", "item": _function(""), "output_index": 0}
    ]
    if event == "function_call_arguments.done":
        events.append(
            {"type": "response." + event, "output_index": 0, "arguments": args}
        )
    if event == "output_item.done":
        events.append(
            {"type": "response." + event, "output_index": 0, "item": _function(args)}
        )
    response = {"status": "completed"}
    if event == "completed":
        response["output"] = [_function(args)]
    events.append({"type": "response.completed", "response": response})
    assert not list(decoder.feed(_sse(*events)))
    call, reason = _tool_end(decoder)
    assert call["function"]["arguments"] == args and reason == "tool_calls"


def test_messages_no_deltas_preserves_empty_input_and_signed_state():
    route = Route(MANTLE, "messages/example")
    decoder = Stream(route)
    events = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "marker"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "a",
                "name": "lookup",
                "input": {},
            },
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]
    assert not list(decoder.feed(_sse(*events)))
    call, reason = _tool_end(decoder)
    assert call["function"]["arguments"] == "{}" and reason == "tool_calls"
    history = [
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
    ]
    blocks = route.payload({"messages": history})["messages"][0]["content"]
    assert blocks[0] == {"type": "thinking", "thinking": "marker", "signature": "sig"}
    assert blocks[1] == events[4]["content_block"]


def test_converse_preserves_reasoning_and_redacted_blocks_on_followup():
    route = Route(RUNTIME, "converse/example")
    parts = [
        {"reasoningContent": {"reasoningText": {"text": "marker", "signature": "sig"}}},
        {"reasoningContent": {"redactedContent": "YQ=="}},
        _converse_tool(),
    ]
    full = route.completion(
        {"output": {"message": {"content": parts}}, "stopReason": "tool_use"}
    )
    msg = full["choices"][0]["message"]
    assert msg["content"] == ""
    assert route.payload({"messages": [msg]})["messages"][0]["content"] == parts
    with pytest.raises(ValueError, match="between models"):
        Route(RUNTIME, "converse/another").payload({"messages": [msg]})


def test_responses_preserves_stateless_reasoning_with_tool_result():
    route = Route(RUNTIME, "responses/us.openai.gpt-5.4")
    items = [
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
        _function(),
    ]
    response = {"output": items, "status": "completed"}
    msg = route.completion(response)["choices"][0]["message"]
    assert msg["content"] == ""
    decoder = Stream(route)
    assert not list(
        decoder.feed(_sse({"type": "response.completed", "response": response}))
    )
    streamed, _ = _tool_end(decoder)
    for calls in (msg["tool_calls"], [streamed]):
        followup = route.payload(
            {
                "messages": [
                    {"role": "assistant", "tool_calls": calls},
                    {"role": "tool", "tool_call_id": "a", "content": "result"},
                ]
            }
        )
        assert not followup["store"]
        assert followup["input"] == items + [
            {"type": "function_call_output", "call_id": "a", "output": "result"}
        ]


def test_cache_and_reasoning_usage_in_complete_and_streamed_replies():
    usage = {
        "inputTokens": 10,
        "cacheReadInputTokens": 30,
        "cacheWriteInputTokens": 5,
        "outputTokens": 2,
        "totalTokens": 47,
    }
    route = Route(RUNTIME, "converse/example")
    counts = route.completion(
        {
            "output": {"message": {"content": []}},
            "stopReason": "end_turn",
            "usage": usage,
        }
    )["usage"]
    assert counts["prompt_tokens"] == 45 and counts["total_tokens"] == 47
    assert counts["prompt_tokens_details"] == {
        "cached_tokens": 30,
        "cache_write_tokens": 5,
    }
    claude = Route(MANTLE, "messages/example").completion(
        {
            "content": [],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_read_input_tokens": 30,
                "cache_creation_input_tokens": 5,
            },
        }
    )
    assert claude["usage"] == counts
    response = {
        "status": "completed",
        "usage": {
            "input_tokens": 45,
            "input_tokens_details": {"cached_tokens": 30},
            "output_tokens": 7,
            "output_tokens_details": {"reasoning_tokens": 3},
        },
    }
    route = Route(RUNTIME, "responses/example")
    decoder = Stream(route)
    assert not list(
        decoder.feed(_sse({"type": "response.completed", "response": response}))
    )
    streamed = json.loads(decoder.end().splitlines()[0][6:])["usage"]
    assert streamed == route.completion(response)["usage"]
    assert streamed["total_tokens"] == 52
    assert streamed["prompt_tokens_details"]["cached_tokens"] == 30
    assert streamed["completion_tokens_details"]["reasoning_tokens"] == 3
