"""Regional endpoints for the SDK's OpenAI-compatible generation client."""

import re
from typing import Optional, Tuple


def endpoint(provider: str, region: str, base_url: Optional[str]) -> Tuple[str, str, str]:
    if provider == "bedrock_mantle":
        service = "bedrock-mantle"
        base = base_url or f"https://bedrock-mantle.{region}.api.aws/v1"
        pattern = r"https://bedrock-mantle\.([a-z0-9-]+)\.api\.aws/(?:openai/)?v1"
    else:
        service = "bedrock"
        base = base_url or f"https://bedrock-runtime.{region}.amazonaws.com/openai/v1"
        pattern = r"https://bedrock-runtime\.([a-z0-9-]+)\.amazonaws\.com/openai/v1"
    match = re.fullmatch(pattern, base.rstrip("/"))
    if not match:
        raise ValueError("Expected a regional AWS endpoint for the selected Bedrock provider")
    return base.rstrip("/"), service, match.group(1)
