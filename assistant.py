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
    python assistant.py demo --no-profile         # 冷启动：假装还没有长期画像
    python assistant.py now                       # 用你真实的 timeline.db 和 profile.json 试一次

长期记忆（Phase 4）：读取 habits.py 生成的 profile.json。回归时如果正处在「黄金专注时段」，
或者把你从断点拉走的正是你「免疫力低」的软件（如微信），就进入「护卫模式」：
那句提醒会帮你守住注意力（「黄金时段还剩 40 分钟，微信先放放……」）。
要不要护卫由本地规则判断，大模型只负责措辞。
没有画像 / 画像还在采集中 / 文件坏了 / 太久没更新 → 当作没有画像，提醒和以前完全一样。

大模型：DeepSeek（见 llm.py）。复制 .env.example 为 .env，填入 DEEPSEEK_API_KEY。
没有 Key / 网络失败时，自动退回本地规则提醒，不会报错退出。全程零第三方依赖。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from insights import (FocusBlock, Segment, build_focus_blocks, find_breakpoint,
                      load_segments)
from llm import LLMUnavailable, chat_json, load_env
from tracker import DB_PATH, open_db

MAX_CHARS = 50                 # 提醒最长字数
AWAY_THRESHOLD = 300.0         # 离开断点至少 5 分钟才算「回归事件」，否则不打扰
PROFILE_PATH = Path(__file__).resolve().with_name("profile.json")
PROFILE_MAX_AGE_DAYS = 30      # 画像超过 30 天没更新（tracker 很久没跑）就不再信它
GOLDEN_MIN_LEFT = 10           # 黄金时段只剩不到 10 分钟，就不值得「护卫」了

# 标题里只有这些泛泛的词时，几乎猜不出在干什么（本地兜底判断用）
VAGUE_TITLES = {"", "[无标题]", "新标签页", "new tab", "微信", "qq", "桌面", "program manager",
                "文件资源管理器", "此电脑", "开始", "搜索"}


# ---------------------------------------------------------------------------
# 回归事件 & 上下文组装
# ---------------------------------------------------------------------------
@dataclass
class ReturnEvent:
    breakpoint: FocusBlock
    before: list[FocusBlock]      # 断点之前的专注块（最多 2 个）
    after: list[FocusBlock]       # 断点之后到现在发生的事（开会/离开/别的工作）
    away_sec: float               # 离开断点多久了
    cut_by: FocusBlock | None = None   # 紧跟在断点后面的那一块：是谁把你从断点拉走的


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
    return ReturnEvent(bp, before, after, away, blocks[i + 1] if i + 1 < len(blocks) else None)


# ---------------------------------------------------------------------------
# 长期记忆：读画像 → 判断要不要「护卫」
# ---------------------------------------------------------------------------
def load_profile(path: Path = PROFILE_PATH, now: float | None = None) -> dict | None:
    """读 profile.json。任何不可用的情况（没有、坏了、采集中、太旧）都返回 None，绝不抛异常。"""
    try:
        p = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(p, dict) or p.get("status") != "ready" or not isinstance(p.get("tags"), dict):
            return None
        built = datetime.fromisoformat(p["built_at"]).timestamp()
        if (now or time.time()) - built > PROFILE_MAX_AGE_DAYS * 86400:
            return None
        return p
    except Exception:  # noqa: BLE001  画像只是锦上添花，读不出来就当没有
        return None


@dataclass
class Guard:
    golden_span: str | None = None     # 「09:30-11:30」：现在正处在这个黄金时段里
    golden_left_min: int = 0           # 黄金时段还剩多少分钟
    weak_app: str | None = None        # 把你从断点拉走的、你免疫力低的软件
    weak_fail_rate: float = 0.0        # 被它拉走后当天没回来的比例
    reasons: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return bool(self.golden_span or self.weak_app)


def _clock_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _evidence(profile: dict, key: str):
    tag = profile["tags"].get(key)
    return tag.get("evidence") if isinstance(tag, dict) else None


def guard_for(ev: ReturnEvent, profile: dict | None, now: float) -> Guard | None:
    """有画像时返回 Guard（.active 表示要不要进入护卫模式）；没画像返回 None。
    判断全部由本地规则完成，大模型只负责把它说成人话。每一项单独容错：
    用户手改坏了某个字段，只是跳过那一项。"""
    if not profile:
        return None
    g = Guard()
    try:
        gold = _evidence(profile, "golden_hours")
        if isinstance(gold, dict):
            start, end = _clock_min(gold["start"]), _clock_min(gold["end"])
            t = datetime.fromtimestamp(now)
            cur = t.hour * 60 + t.minute
            if start <= cur < end and end - cur >= GOLDEN_MIN_LEFT:
                g.golden_span = f"{gold['start']}-{gold['end']}"
                g.golden_left_min = end - cur
                g.reasons.append("黄金时段")
    except Exception:  # noqa: BLE001
        pass
    try:
        if ev.cut_by is not None and ev.cut_by.state == "active":
            from canvas import app_name        # 函数内导入：canvas 在顶部导入了本模块
            cut = app_name(ev.cut_by.process)
            for x in _evidence(profile, "interrupters") or []:
                if x.get("app") == cut and x.get("immunity") == "低":
                    g.weak_app, g.weak_fail_rate = cut, float(x.get("fail_rate") or 0)
                    g.reasons.append(cut)
                    break
    except Exception:  # noqa: BLE001
        pass
    return g


def guard_info(g: Guard) -> dict:
    info: dict = {"护卫模式": g.active}
    if g.golden_span:
        info["现在处于黄金专注时段"] = (f"是（用户平时 {g.golden_span} 最能沉下心），"
                                f"还剩约 {g.golden_left_min} 分钟")
    if g.weak_app:
        info["把用户从断点拉走的软件"] = (f"{g.weak_app}：用户对它免疫力低，被它拉走后 "
                                    f"{g.weak_fail_rate:.0%} 的情况当天没再回到原任务")
    return info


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


def build_context(ev: ReturnEvent, guard: Guard | None = None) -> dict:
    """只放进程名、核心标题和分钟数。不含完整路径和具体时间点，尽量少暴露隐私。
    有画像时多一段「长期画像」；没画像时和 Phase 4 之前完全一样。"""
    ctx = {
        "回归事件": f"用户离开断点约 {_minutes(ev.away_sec)} 分钟后，刚刚重新开始操作电脑",
        "断点_深度工作": _block_info(ev.breakpoint),
        "断点之前": [_block_info(b) for b in ev.before],
        "断点之后到现在": [_block_info(b) for b in ev.after],
    }
    if guard is not None:
        ctx["长期画像"] = guard_info(guard)
    return ctx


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
1. action = "remind"：message 是一句提醒，控制在 35 个字左右，**绝对不能超过 {MAX_CHARS} 个字符**（英文字母、数字、空格都算字符），超长会被截断。
   格式参考（38 字）：「在 VS Code 写 insights.py 40 分钟，被群聊打断，建议继续测 recall。」
   - 可以把 Code.exe 这类进程名说成用户熟悉的软件名（VS Code、Chrome、微信等）。
   - 下一步建议必须能从标题推出来；推不出具体下一步，就只说「从这里接着做」，不要编造。
   - 不要寒暄，不要「欢迎回来」，不要表情符号，不要解释你的推理。
2. action = "ask"：如果标题信息太少（如只有「微信」「新标签页」这类），连用户在做什么任务都猜不出，
   就不要硬猜，message 写一句不超过 15 个字的反问，帮用户自己回想，如「你刚才在微信里处理什么？」。
   这句话只会被显示出来，用户不会回答你，所以不要写成要求用户回复的语气。
3. 长期画像（可能没有）：如果上下文里有「长期画像」且「护卫模式」为 true，说明此刻的注意力特别值得守住，
   remind 要带一点「护卫」感，帮用户把注意力拉回来：
   - 用半句话点出理由：黄金时段还剩多少分钟，和/或刚把他拉走的是他最难抵抗的软件（建议那个软件先放放）；
   - 另外半句仍然是接上断点的具体动作，这才是重点，不能被理由挤掉；
   - 像靠谱的搭档在帮他挡事，而不是批评他：不说教、不恐吓、不用感叹号、不说「又」「总是」；
   - 字数限制不变。参考（36 字）：「黄金时段还剩 40 分钟，微信先放放：接着在 VS Code 写 insights.py。」
   「护卫模式」为 false 或没有「长期画像」时，按普通提醒写，不要提画像。

只输出一个 json 对象，不要任何其他文字，格式示例：
{{"action": "remind", "message": "你之前在 VS Code 里写 insights.py 投入了 40 分钟，……"}}"""


def build_user_message(ctx: dict) -> str:
    return "工作轨迹上下文（JSON）：\n" + json.dumps(ctx, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 大模型调用（DeepSeek，见 llm.py）
# ---------------------------------------------------------------------------
def call_llm(ctx: dict) -> dict:
    data = chat_json(SYSTEM_PROMPT, build_user_message(ctx), max_tokens=200)
    # JSON 模式只保证「是 JSON」，不保证字段对：在代码里校验
    if data.get("action") not in ("remind", "ask") or not isinstance(data.get("message"), str) \
            or not data["message"].strip():
        raise LLMUnavailable(f"模型输出字段不符合约定：{data}")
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


def offline_decide(ev: ReturnEvent, guard: Guard | None = None) -> dict:
    bp = ev.breakpoint
    app, mins = friendly_app(bp.process), _minutes(bp.active_sec)
    if is_vague(bp):
        return {"action": "ask", "message": f"你刚才在{app}里处理什么？"}
    if guard is not None and guard.active:
        why = []
        if guard.golden_span:
            why.append(f"黄金时段还剩{guard.golden_left_min}分钟")
        if guard.weak_app:
            why.append(f"{guard.weak_app}先放放")
        head, tail = "，".join(why) + f"：接着在 {app} 处理「", "」。"
    else:
        interrupted = "，中间被打断过" if bp.interruptions else ""
        head, tail = f"你之前在 {app} 里处理「", f"」{mins}分钟{interrupted}，从这里接着做。"
    title, room = main_title(bp.title), MAX_CHARS - len(head) - len(tail)
    if len(title) > room:
        title = title[:max(4, room - 1)] + "…"
    return {"action": "remind", "message": head + title + tail}


def enforce_length(msg: str, limit: int) -> str:
    """超长时优先在最后一个完整分句处截断（，；。），实在找不到再硬截加省略号。"""
    msg = msg.strip().replace("\n", "")
    if len(msg) <= limit:
        return msg
    head = msg[:limit]
    cut = max(head.rfind(p) for p in "，,；;。")
    if cut >= limit // 2:                 # 截断点太靠前会丢掉太多信息，那就硬截
        return head[:cut] + "。"
    return msg[:limit - 1] + "…"


# ---------------------------------------------------------------------------
# 主流程（纯后台：只打印，不弹窗、不等待输入）
# ---------------------------------------------------------------------------
def decide(ev: ReturnEvent, offline: bool, guard: Guard | None = None) -> dict:
    if not offline:
        try:
            return call_llm(build_context(ev, guard))
        except LLMUnavailable as exc:
            print(f"  （大模型不可用：{exc} → 使用本地规则）")
    result = offline_decide(ev, guard)
    result["_model"] = "本地规则"
    return result


def show_card(message: str, source: str, guard: Guard | None = None) -> None:
    line = "─" * 56
    mode = f" · 护卫模式（{'、'.join(guard.reasons)}）" if guard and guard.active else ""
    print(f"\n┌{line}┐\n  {message}\n└{line}┘\n  来源：{source}，{len(message)} 字{mode}")


def run_assistant(blocks: list[FocusBlock], now: float, args, profile: dict | None = None) -> None:
    ev = detect_return_event(blocks, now)
    if ev is None:
        print("没有检测到需要提醒的回归事件（没有深度工作断点，或离开时间太短）。保持静默。")
        return

    guard = guard_for(ev, profile, now)
    print(f"检测到回归事件：离开断点约 {_minutes(ev.away_sec)} 分钟。"
          + ("（没有可用的长期画像，按普通提醒）" if guard is None else ""))
    if args.dry_run:
        print("\n===== 将要发给大模型的内容（system 提示词省略）=====")
        print(build_user_message(build_context(ev, guard)))
        print("\n（--dry-run：未联网）")
        return

    result = decide(ev, args.offline, guard)
    # remind 和 ask 一视同仁：都只是打印一句话，打印完本次任务立即结束，绝不等待回答
    limit = MAX_CHARS if result["action"] == "remind" else 20
    show_card(enforce_length(result["message"], limit), result.get("_model", ""),
              guard if result["action"] == "remind" else None)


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


def demo_profile(now: float) -> dict:
    """演示用画像（虚构）：黄金时段正好罩住「现在」，微信免疫力低。"""
    t = datetime.fromtimestamp(now)
    cur = t.hour * 60 + t.minute
    start = max(0, (cur - 60) // 30 * 30)
    end = min(24 * 60, (cur + GOLDEN_MIN_LEFT) // 30 * 30 + 30)

    def hhmm(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"
    return {"status": "ready", "built_at": t.isoformat(timespec="seconds"), "tags": {
        "golden_hours": {"evidence": {"start": hhmm(start), "end": hhmm(end)}},
        "interrupters": {"evidence": [{"app": "微信", "immunity": "低", "fail_rate": 0.5}]},
    }}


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
        p.add_argument("--no-profile", action="store_true", help="不用长期画像（模拟冷启动）")
        if name == "demo":
            p.add_argument("--scenario", choices=["meeting", "lunch", "vague"], default="meeting")
    args = parser.parse_args()

    now = time.time()
    if args.cmd == "demo":
        print(f"===== 演示场景：{args.scenario}（虚构数据）=====")
        blocks = scenario(args.scenario, now)
        profile = None if args.no_profile else demo_profile(now)
    else:
        if not DB_PATH.exists():
            print("还没有数据库，请先运行：python tracker.py run")
            return
        conn = open_db()
        blocks = build_focus_blocks(load_segments(conn, now - 4 * 3600))
        conn.close()
        profile = None if args.no_profile else load_profile(now=now)
    run_assistant(blocks, now, args, profile)


if __name__ == "__main__":
    main()
