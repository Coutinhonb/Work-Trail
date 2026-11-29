"""
唤醒助理 Demo —— 「回归事件」发生时，用一句话帮你切回上下文。

纯后台、零打扰：不弹窗、不抢焦点、不等待任何输入。打印一句话，本次任务即结束。

流程：
    专注块（insights.py） → 识别断点 → 组装极简上下文 → 大模型
        ├─ 能猜出来 → 打印一句 ≤50 字的提醒
        └─ 标题太少猜不出 → 打印一句反问（如「你刚才在微信里处理什么？」），供你自己回想，不等回答

用法：
    python assistant.py demo                      # 默认场景：开完一小时长会回来
    python assistant.py demo --scenario lunch     # 吃完饭回来
    python assistant.py demo --scenario vague     # 标题信息太少 → 打印一句反问
    python assistant.py demo --dry-run            # 只打印「将要发给大模型的内容」，不联网
    python assistant.py demo --offline            # 不调大模型，用本地规则生成提醒
    python assistant.py now                       # 用你真实的 timeline.db 试一次

大模型配置：复制 .env.example 为 .env，填入 ANTHROPIC_API_KEY。
需要 anthropic SDK（可选依赖，仅本文件使用）：pip install -r requirements-ai.txt
没有 Key / 没装 SDK / 网络失败时，自动退回本地规则提醒，不会报错退出。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from insights import (FocusBlock, Segment, build_focus_blocks, find_breakpoint,
                      load_segments)
from tracker import DB_PATH, open_db

ROOT = Path(__file__).resolve().parent
MAX_CHARS = 50                 # 提醒最长字数
AWAY_THRESHOLD = 300.0         # 离开断点至少 5 分钟才算「回归事件」，否则不打扰
DEFAULT_MODEL = "claude-opus-5-5"

# 标题里只有这些泛泛的词时，几乎猜不出在干什么（本地兜底判断用）
VAGUE_TITLES = {"", "[无标题]", "新标签页", "new tab", "微信", "qq", "桌面", "program manager",
                "文件资源管理器", "此电脑", "开始", "搜索"}


# ---------------------------------------------------------------------------
# 配置：读取 .env（只用标准库，不依赖 python-dotenv）
# ---------------------------------------------------------------------------
def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if value and key not in os.environ:      # 已有的环境变量优先
            os.environ[key] = value


# ---------------------------------------------------------------------------
# 回归事件 & 上下文组装
# ---------------------------------------------------------------------------
@dataclass
class ReturnEvent:
    breakpoint: FocusBlock
    before: list[FocusBlock]      # 断点之前的专注块（最多 2 个）
    after: list[FocusBlock]       # 断点之后到现在发生的事（开会/离开/别的工作）
    away_sec: float               # 离开断点多久了


def detect_return_event(blocks: list[FocusBlock], now: float) -> ReturnEvent | None:
    """在「重新开始敲键盘」的那一刻调用。有值得找回的断点、且离开够久才返回事件。"""
    bp = find_breakpoint(blocks)
    if bp is None:
        return None
    away = now - bp.end
    if away < AWAY_THRESHOLD:
        return None
    i = blocks.index(bp)
    before = [b for b in blocks[:i] if b.is_focus][-2:]
    after = [b for b in blocks[i + 1:] if b.is_focus or b.state != "active"]
    return ReturnEvent(bp, before, after, away)


def _minutes(sec: float) -> int:
    return max(1, round(sec / 60))


def _block_info(b: FocusBlock) -> dict:
    if b.state == "idle":
        return {"活动": "离开电脑（无键鼠操作）", "时长_分钟": _minutes(b.end - b.start)}
    if b.state == "no_window":
        return {"活动": "锁屏", "时长_分钟": _minutes(b.end - b.start)}
    info = {"软件": b.process, "窗口标题": b.title, "净投入_分钟": _minutes(b.active_sec)}
    if b.interruptions:
        counts = Counter(s.process for s in b.interruptions)
        info["期间被打断"] = "，".join(f"{p} {n} 次" for p, n in counts.most_common(3))
    return info


def build_context(ev: ReturnEvent) -> dict:
    """只放进程名、核心标题和分钟数。不含完整路径和具体时间点，尽量少暴露隐私。"""
    return {
        "回归事件": f"用户离开断点约 {_minutes(ev.away_sec)} 分钟后，刚刚重新开始操作电脑",
        "断点_深度工作": _block_info(ev.breakpoint),
        "断点之前": [_block_info(b) for b in ev.before],
        "断点之后到现在": [_block_info(b) for b in ev.after],
    }


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = f"""你是一个极度克制的工作助理，住在用户的电脑里。用户刚刚从一次中断（开会、吃饭、被拉走）回到电脑前。
你的唯一任务：用一句话帮用户在一秒钟内切回中断前的工作上下文。

你只能看到用户工作时各个窗口的「软件名 + 窗口标题 + 停留时长」，看不到屏幕内容。请从标题的切换逻辑里推理：
- 用户在做什么任务（从文件名、网页标题、项目名推断），在断点前投入了多久，被什么打断；
- 断点前后的窗口之间有什么关联（例如先查文档再写代码，说明在照着文档实现某功能）；
- 合理的下一步是什么。

输出规则：
1. action = "remind"：message 是一句不超过 {MAX_CHARS} 个汉字的提醒。格式参考：「你之前在 VS Code 里写 insights.py 投入了 40 分钟，中间被群聊打断，建议现在继续测试 recall 功能。」
   - 可以把 Code.exe 这类进程名说成用户熟悉的软件名（VS Code、Chrome、微信等）。
   - 下一步建议必须能从标题推出来；推不出具体下一步，就只说「从这里接着做」，不要编造。
   - 不要寒暄，不要「欢迎回来」，不要表情符号，不要解释你的推理。
2. action = "ask"：如果标题信息太少（如只有「微信」「新标签页」这类），连用户在做什么任务都猜不出，
   就不要硬猜，message 写一句不超过 15 个字的反问，帮用户自己回想，如「你刚才在微信里处理什么？」。
   这句话只会被显示出来，用户不会回答你，所以不要写成要求用户回复的语气。"""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["remind", "ask"]},
        "message": {"type": "string"},
    },
    "required": ["action", "message"],
    "additionalProperties": False,
}


def build_user_message(ctx: dict) -> str:
    return "工作轨迹上下文（JSON）：\n" + json.dumps(ctx, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 大模型调用（anthropic SDK，可选依赖）
# ---------------------------------------------------------------------------
class LLMUnavailable(Exception):
    """没有 Key、没装 SDK、网络失败、被拒绝等 → 调用方退回本地规则。"""


def call_llm(ctx: dict) -> dict:
    try:
        import anthropic
    except ImportError as exc:
        raise LLMUnavailable("没有安装 anthropic SDK（pip install -r requirements-ai.txt）") from exc
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        raise LLMUnavailable("没有配置 ANTHROPIC_API_KEY（复制 .env.example 为 .env 并填写）")

    client = anthropic.Anthropic(timeout=30.0, max_retries=1)
    try:
        response = client.beta.messages.create(
            model=os.environ.get("WORKTRAIL_MODEL", DEFAULT_MODEL),
            max_tokens=16000,
            # 一句话的小任务，用低推理强度：更快、更省
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": RESPONSE_SCHEMA}},
            # 安全分类器偶发误拒时，服务端自动换备用模型重试
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": build_user_message(ctx)}],
        )
    except anthropic.AuthenticationError as exc:
        raise LLMUnavailable("API Key 无效") from exc
    except anthropic.RateLimitError as exc:
        raise LLMUnavailable("请求太频繁，被限流了") from exc
    except anthropic.APIStatusError as exc:
        raise LLMUnavailable(f"API 返回错误 {exc.status_code}：{exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMUnavailable("网络连接失败") from exc

    if response.stop_reason == "refusal":
        raise LLMUnavailable("模型拒绝了这次请求")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMUnavailable(f"模型输出无法解析：{text[:80]}") from exc
    data["_model"] = response.model
    return data


# ---------------------------------------------------------------------------
# 本地规则兜底（离线也能用）
# ---------------------------------------------------------------------------
def is_vague(b: FocusBlock) -> bool:
    title = b.title.strip().lower()
    return title in VAGUE_TITLES or title == Path(b.process).stem.lower()


FRIENDLY_APPS = {"code": "VS Code", "msedge": "Edge", "chrome": "Chrome", "firefox": "Firefox",
                 "weixin": "微信", "wechat": "微信", "qq": "QQ", "explorer": "资源管理器",
                 "winword": "Word", "excel": "Excel", "powerpnt": "PPT", "notepad": "记事本"}


def friendly_app(process: str) -> str:
    stem = Path(process).stem
    return FRIENDLY_APPS.get(stem.lower(), stem)


def main_title(title: str) -> str:
    """「insights.py - vibecoding项目 - Visual Studio Code」→「insights.py」：取第一段最具体的部分。"""
    for sep in (" - ", " — ", " | ", " – "):
        if sep in title:
            return title.split(sep)[0].strip()
    return title.strip()


def offline_decide(ev: ReturnEvent) -> dict:
    bp = ev.breakpoint
    app, mins = friendly_app(bp.process), _minutes(bp.active_sec)
    if is_vague(bp):
        return {"action": "ask", "message": f"你刚才在{app}里处理什么？"}
    interrupted = "，中间被打断过" if bp.interruptions else ""
    head, tail = f"你之前在 {app} 里处理「", f"」{mins}分钟{interrupted}，从这里接着做。"
    title, room = main_title(bp.title), MAX_CHARS - len(head) - len(tail)
    if len(title) > room:
        title = title[:max(4, room - 1)] + "…"
    return {"action": "remind", "message": head + title + tail}


def enforce_length(msg: str, limit: int) -> str:
    msg = msg.strip().replace("\n", "")
    return msg if len(msg) <= limit else msg[:limit - 1] + "…"


# ---------------------------------------------------------------------------
# 主流程（纯后台：只打印，不弹窗、不等待输入）
# ---------------------------------------------------------------------------
def decide(ev: ReturnEvent, offline: bool) -> dict:
    if not offline:
        try:
            return call_llm(build_context(ev))
        except LLMUnavailable as exc:
            print(f"  （大模型不可用：{exc} → 使用本地规则）")
    result = offline_decide(ev)
    result["_model"] = "本地规则"
    return result


def show_card(message: str, source: str) -> None:
    line = "─" * 56
    print(f"\n┌{line}┐\n  {message}\n└{line}┘\n  来源：{source}，{len(message)} 字")


def run_assistant(blocks: list[FocusBlock], now: float, args) -> None:
    ev = detect_return_event(blocks, now)
    if ev is None:
        print("没有检测到需要提醒的回归事件（没有深度工作断点，或离开时间太短）。保持静默。")
        return

    print(f"检测到回归事件：离开断点约 {_minutes(ev.away_sec)} 分钟。")
    if args.dry_run:
        print("\n===== 将要发给大模型的内容（system 提示词省略）=====")
        print(build_user_message(build_context(ev)))
        print("\n（--dry-run：未联网）")
        return

    result = decide(ev, args.offline)
    # remind 和 ask 一视同仁：都只是打印一句话，打印完本次任务立即结束，绝不等待回答
    limit = MAX_CHARS if result["action"] == "remind" else 20
    show_card(enforce_length(result["message"], limit), result.get("_model", ""))


# ---------------------------------------------------------------------------
# 演示场景（虚构数据，时间相对「现在」倒推）
# ---------------------------------------------------------------------------
def scenario(name: str, now: float) -> list[FocusBlock]:
    plan = {
        # 写 insights.py 40 分钟（中途回了两次群消息）→ 群聊 3 分钟 → 去开了一小时会
        "meeting": [
            (300, "msedge.exe", "专注块聚合算法 - 讨论记录 - Microsoft Edge"),
            (1200, "Code.exe", "insights.py - vibecoding项目 - Visual Studio Code"),
            (40, "Weixin.exe", "项目群"),
            (900, "Code.exe", "insights.py - vibecoding项目 - Visual Studio Code"),
            (25, "Weixin.exe", "项目群"),
            (300, "Code.exe", "insights.py - vibecoding项目 - Visual Studio Code"),
            (180, "Weixin.exe", "项目群"),
            (3600, "idle", ""),
        ],
        # 查 SQLite 文档 → 照着改 tracker.py → 去吃饭 50 分钟
        "lunch": [
            (900, "chrome.exe", "sqlite3 — DB-API 2.0 interface - Python 3.12 文档 - Google Chrome"),
            (1500, "Code.exe", "tracker.py - vibecoding项目 - Visual Studio Code"),
            (60, "chrome.exe", "sqlite3 — DB-API 2.0 interface - Python 3.12 文档 - Google Chrome"),
            (400, "Code.exe", "tracker.py - vibecoding项目 - Visual Studio Code"),
            (3000, "idle", ""),
        ],
        # 只有泛泛的标题，猜不出在干嘛 → 打印一句反问
        "vague": [
            (1200, "Weixin.exe", "微信"),
            (720, "chrome.exe", "新标签页"),
            (2700, "idle", ""),
        ],
    }[name]
    total = sum(d for d, *_ in plan)
    t, segs = now - total, []
    for dur, proc, title in plan:
        state = "idle" if proc == "idle" else "active"
        segs.append(Segment(t, t + dur, state, "[空闲]" if state == "idle" else proc, title))
        t += dur
    return build_focus_blocks(segs)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    load_env()

    parser = argparse.ArgumentParser(description="唤醒助理 Demo")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("demo", "now"):
        p = sub.add_parser(name)
        p.add_argument("--dry-run", action="store_true", help="只打印发给大模型的内容，不联网")
        p.add_argument("--offline", action="store_true", help="不调大模型，用本地规则")
        if name == "demo":
            p.add_argument("--scenario", choices=["meeting", "lunch", "vague"], default="meeting")
    args = parser.parse_args()

    now = time.time()
    if args.cmd == "demo":
        print(f"===== 演示场景：{args.scenario}（虚构数据）=====")
        blocks = scenario(args.scenario, now)
    else:
        if not DB_PATH.exists():
            print("还没有数据库，请先运行：python tracker.py run")
            return
        conn = open_db()
        blocks = build_focus_blocks(load_segments(conn, now - 4 * 3600))
        conn.close()
    run_assistant(blocks, now, args)


if __name__ == "__main__":
    main()
