"""Minimal OpenAI-compatible chat-completions client (standard library only).

Works with any endpoint that speaks ``POST {base_url}/chat/completions``:
OpenAI, DeepSeek, Volcengine Ark (豆包), Moonshot, Ollama, vLLM, LM Studio, ...

Configuration (environment variables, all optional):
  WEREWOLF_LLM_BASE_URL   default https://api.openai.com/v1
  WEREWOLF_LLM_MODEL      default gpt-4o-mini
  WEREWOLF_LLM_API_KEY    fallback chain: OPENAI_API_KEY, DEEPSEEK_API_KEY, ARK_API_KEY
  WEREWOLF_LLM_TIMEOUT    default per-call timeout in seconds (30)
  WEREWOLF_LLM_TEMPERATURE default sampling temperature (unset = server default)
A seat can override model / base_url / temperature / api_key_env individually.
"""

import json
import os
import socket
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TIMEOUT_S = 30.0
API_KEY_ENV_CHAIN = ("WEREWOLF_LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ARK_API_KEY")
MAX_TOKENS_ENV = "WEREWOLF_LLM_MAX_TOKENS"


class LLMError(Exception):
    """A model call failed (timeout, transport, HTTP status or malformed body)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


def default_timeout() -> float:
    raw = os.environ.get("WEREWOLF_LLM_TIMEOUT", "")
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if value > 0 else DEFAULT_TIMEOUT_S


def resolve_config(model: str = "", base_url: str = "", api_key_env: str = "", temperature=None) -> dict:
    base = (base_url or os.environ.get("WEREWOLF_LLM_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    mdl = (model or os.environ.get("WEREWOLF_LLM_MODEL") or DEFAULT_MODEL).strip()
    key = ""
    for env_name in ([api_key_env] if api_key_env else []) + list(API_KEY_ENV_CHAIN):
        if env_name and os.environ.get(env_name):
            key = os.environ[env_name]
            break
    temp = temperature
    if temp is None and os.environ.get("WEREWOLF_LLM_TEMPERATURE", "").strip():
        try:
            temp = float(os.environ["WEREWOLF_LLM_TEMPERATURE"])
        except ValueError:
            temp = None
    return {"base_url": base, "model": mdl, "api_key": key, "temperature": temp}


def _endpoint(base_url: str) -> str:
    return base_url if base_url.endswith("/chat/completions") else base_url + "/chat/completions"


def chat_completion(messages, model: str = "", base_url: str = "", api_key_env: str = "", temperature=None, timeout: float = DEFAULT_TIMEOUT_S, max_tokens=None) -> dict:
    """One non-streaming chat completion.  Returns {"content", "model", "usage"}."""
    cfg = resolve_config(model=model, base_url=base_url, api_key_env=api_key_env, temperature=temperature)
    url = _endpoint(cfg["base_url"])
    body = {"model": cfg["model"], "messages": messages, "stream": False}
    if cfg["temperature"] is not None:
        body["temperature"] = cfg["temperature"]
    if max_tokens is None and os.environ.get(MAX_TOKENS_ENV, "").strip().isdigit():
        max_tokens = int(os.environ[MAX_TOKENS_ENV])
    if max_tokens:
        body["max_tokens"] = int(max_tokens)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(0.01, float(timeout))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:  # noqa: BLE001 - best effort error detail
            detail = ""
        raise LLMError("LLM_HTTP_ERROR", f"模型服务返回 HTTP {e.code}：{detail or e.reason}")
    except (socket.timeout, TimeoutError):
        raise LLMError("LLM_TIMEOUT", f"模型在 {round(float(timeout), 2)} 秒内没有响应")
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise LLMError("LLM_TIMEOUT", f"模型在 {round(float(timeout), 2)} 秒内没有响应")
        raise LLMError("LLM_UNREACHABLE", f"无法连接模型服务 {url}：{e.reason}")
    except OSError as e:
        raise LLMError("LLM_UNREACHABLE", f"调用模型服务 {url} 失败：{e}")
    try:
        data = json.loads(raw)
    except ValueError:
        raise LLMError("LLM_BAD_RESPONSE", f"模型服务返回的不是 JSON：{raw[:200]}")
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise LLMError("LLM_BAD_RESPONSE", f"模型响应缺少 choices[0].message.content：{raw[:200]}")
    if isinstance(content, list):  # content parts
        content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return {"content": content or "", "model": data.get("model") or cfg["model"], "usage": data.get("usage")}
