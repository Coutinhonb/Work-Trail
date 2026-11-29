"""
大模型调用层 —— DeepSeek（OpenAI 兼容接口），纯标准库实现，零第三方依赖。

项目规定（见 AGENTS.md）：所有大模型功能固定使用 deepseek-flash，关闭思考模式，走 JSON 输出。

配置（根目录 .env，不进版本控制）：
    DEEPSEEK_API_KEY=sk-...
    DEEPSEEK_BASE_URL=https://api.deepseek.com   # 可选，默认官方地址

任何失败（没 Key、断网、超时、限流、余额不足、输出不是 JSON）都统一抛出 LLMUnavailable，
由调用方退回本地规则 —— 绝不让后台脚本因为大模型而崩溃或卡住。
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODEL = "deepseek-flash"          # 最便宜的一档；旧名 deepseek-chat 在服务端也会被转到它
DEFAULT_BASE_URL = "https://api.deepseek.com"
TIMEOUT = 30                      # 秒


class LLMUnavailable(Exception):
    """大模型暂时用不了 → 调用方退回本地规则。"""


def load_env(path: Path = ROOT / ".env") -> None:
    """读取 .env（只用标准库）。已存在的环境变量优先，不会被覆盖。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if value and key not in os.environ:
            os.environ[key] = value


_HTTP_HINTS = {
    400: "请求格式错误", 401: "API Key 无效", 402: "账户余额不足", 422: "请求参数错误",
    429: "请求太频繁，被限流了", 500: "DeepSeek 服务器故障", 503: "DeepSeek 服务器繁忙",
}


def chat_json(system: str, user: str, max_tokens: int = 400) -> dict:
    """发一轮对话，要求模型返回 JSON 对象，解析后返回 dict。

    注意：DeepSeek 的 JSON 模式要求 system 或 user 里出现 "json" 字样并给出格式示例。
    """
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise LLMUnavailable("没有配置 DEEPSEEK_API_KEY（复制 .env.example 为 .env 并填写）")
    base = os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL).rstrip("/")

    body = {
        "model": MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "thinking": {"type": "disabled"},          # 一两句话的小任务不需要思考：更快、更省
        "response_format": {"type": "json_object"},
        "max_tokens": max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        f"{base}/chat/completions", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})

    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        hint = _HTTP_HINTS.get(exc.code, "API 返回错误")
        raise LLMUnavailable(f"{hint}（HTTP {exc.code}）") from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
        raise LLMUnavailable(f"网络连接失败：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise LLMUnavailable("服务器返回的不是 JSON") from exc

    try:
        choice = data["choices"][0]
        content = (choice["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMUnavailable("服务器返回格式异常") from exc
    if choice.get("finish_reason") == "length":
        raise LLMUnavailable("输出被截断（max_tokens 太小）")
    if not content:
        # JSON 模式下，非 JSON 内容会被替换成空白
        raise LLMUnavailable("模型没有给出有效 JSON")
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise LLMUnavailable(f"模型输出无法解析：{content[:80]}") from exc
    if not isinstance(result, dict):
        raise LLMUnavailable("模型输出不是 JSON 对象")
    result["_model"] = data.get("model", MODEL)
    return result
