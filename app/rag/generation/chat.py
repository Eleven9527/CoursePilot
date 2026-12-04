from app.core.tracing import traced, capture_details
from hashlib import sha256
from opentelemetry import trace
import json
from urllib.request import Request, urlopen

from app.core.config import settings


@traced("llm.chat")
def chat_json(instructions: str, content: dict) -> dict:
    span = trace.get_current_span()
    span.set_attribute("gen_ai.request.model", settings.chat_model)
    span.set_attribute("prompt.version", sha256(instructions.encode()).hexdigest()[:16])
    capture_details(instructions=instructions, input=content)
    if not settings.chat_base_url or not settings.chat_model or settings.chat_model == "your_chat_model_here":
        raise RuntimeError("请先配置 CHAT_BASE_URL 和 CHAT_MODEL")
    headers = {"Content-Type": "application/json"}
    if settings.chat_api_key and settings.chat_api_key != "your_api_key_here":
        headers["Authorization"] = f"Bearer {settings.chat_api_key}"
    request = Request(
        f"{settings.chat_base_url.rstrip('/')}/chat/completions",
        headers=headers,
        data=json.dumps({
            "model": settings.chat_model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(content, ensure_ascii=False)},
            ],
            "response_format": {"type": "json_object"},
        }).encode("utf-8"),
    )
    try:
        with urlopen(request, timeout=45) as response:
            payload = json.load(response)
            message = payload["choices"][0]["message"]["content"]
            capture_details(output_raw=message)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = payload.get("usage", {}).get(key)
                if isinstance(value, int):
                    span.set_attribute("gen_ai.usage." + key, value)
        result = json.loads(message)
        if not isinstance(result, dict):
            raise ValueError("Expected JSON object")
        return result
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("对话模型请求失败，请检查服务地址、模型和鉴权配置") from exc
