"""Run one billable, synthetic SDK generation in us-east-1."""

import asyncio
import json
import os

from hy_memory.agent.llm_provider import LLMProvider
from hy_memory.config import LLMConfig, MemoryConfig


async def main() -> None:
    surface = os.environ["BEDROCK_TEST_SURFACE"]
    endpoint, api = surface.split("-", 1)
    mode = os.environ.get("BEDROCK_TEST_MODE", "text")
    stream = os.environ.get("BEDROCK_TEST_STREAM") == "1"
    key = os.getenv("AWS_BEARER_TOKEN_BEDROCK")
    if endpoint not in {"runtime", "mantle"} or api not in {
        "chat",
        "responses",
        "messages",
        "invoke",
        "converse",
    }:
        raise ValueError("Select one Bedrock API")
    tools = []
    content = "Reply only OK."
    if mode == "tool":
        content = "Call locate now with city Paris. Return only the tool call."
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "locate",
                    "description": "Locate a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ]
    if mode == "image":
        # A synthetic 48 by 48 blue PNG.
        png = "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAAQUlEQVR4nO3OQQ0AMBAEofNvupWx8yBBAHf3YvYDISEhoZj9QEhISChmPxASEhKK2Q+EhISEYvYDISEhoZj9oB368AX3eWaj93YAAAAASUVORK5CYII="
        content = [
            {"type": "text", "text": "Reply in one word with the main color shown."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
        ]
    messages = [{"role": "user", "content": content}]
    for field in ("BASE_URL", "EXTRA_BODY", "EXTRA_HEADERS"):
        os.environ.pop("MEMORY_LLM_" + field, None)
    config = MemoryConfig()
    config.llm = LLMConfig(
        provider="bedrock" if endpoint == "runtime" else "bedrock_mantle",
        model=f"{api}/{os.environ['BEDROCK_TEST_MODEL']}",
        api_key=key or "",
        base_url=(
            "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
            if endpoint == "runtime"
            else "https://bedrock-mantle.us-east-1.api.aws/v1"
        ),
        max_retries=1,
    )
    provider = LLMProvider(config)
    # GPT-OSS counts reasoning against the tool-call budget.
    budget = 512 if mode == "tool" and api in {"chat", "responses"} else 128
    text = name = arguments = ""
    try:
        if stream:
            async for chunk in provider.stream_messages(
                messages, max_tokens=budget, tools=tools
            ):
                for choice in chunk.choices:
                    message = choice.delta
                    text += getattr(message, "content", None) or ""
                    for tc in getattr(message, "tool_calls", None) or []:
                        name += tc.function.name or ""
                        arguments += tc.function.arguments or ""
        else:
            result = await provider.complete_messages(
                messages, max_tokens=budget, tools=tools
            )
            text = result.content
            for call in result.tool_calls or []:
                name = call["function"]["name"]
                arguments = call["function"]["arguments"]
    finally:
        await provider.close()
    if mode == "tool":
        if name != "locate" or json.loads(arguments).get("city") != "Paris":
            raise ValueError("Unexpected tool call")
    elif (
        "blue" if mode == "image" else "ok"
    ) not in text.lower() or "<reasoning>" in text:
        raise ValueError("No expected visible answer")
    print("Bedrock check passed")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=60))
