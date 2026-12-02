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
    python assistant.py last                      # 看最近 5 条自动提醒（-n 10 看更多）
    python assistant.py auto --at <Unix秒>        # tracker 在你回到电脑前时自动调用，一般不用手动跑
    python assistant.py toast-test                # 发一条测试通知，确认右下角能看到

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
import base64
import json
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from insights import (DEEP_FOCUS, FocusBlock, Segment, absorb_passive, build_focus_blocks, load_segments)
import journal
from distractions import COMM_APPS, target as distraction_target
from llm import LLMUnavailable, chat_json, load_env
from tracker import DB_PATH, open_db

MAX_CHARS = 50                 # 提醒最长字数
AWAY_THRESHOLD = 300.0         # 离开断点至少 5 分钟才算「回归事件」，否则不打扰
PROFILE_PATH = Path(__file__).resolve().with_name("profile.json")
PROFILE_MAX_AGE_DAYS = 30      # 画像超过 30 天没更新（tracker 很久没跑）就不再信它
GOLDEN_MIN_LEFT = 10           # 黄金时段只剩不到 10 分钟，就不值得「护卫」了
SESSION_BREAK = 5 * 60         # 连续工作段：在分心目标里待满 5 分钟，这一段就算断了
BREAKPOINT_MAX_AGE = 90 * 60   # 断点必须在「离开」前 90 分钟内还在做；更早的事不再硬拽回去
PICK_MIN = 3 * 60              # 连续工作段的「代表窗口」至少待满 3 分钟，免得路过 1 分钟的资源管理器顶替断点
# 沟通软件、视频/社交网站（名单见 distractions.py）再久也不算「值得找回的工作」：
# 回来提醒「接着聊微信」「接着刷视频」就翻车了。普通网页不排除。
EXIT_SPOKE, EXIT_SILENT = 0, 10   # auto 子进程的退出码：tracker 据此判断这次算不算一次打扰（冷却）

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
    cut_by: FocusBlock | None = None   # 断点之后、离开之前的第一个分心目标：是谁把你从断点拉走的


def is_distraction(b: FocusBlock) -> bool:
    """沟通软件、视频/社交网站：不能当成「值得找回的断点」。"""
    return distraction_target(b.process, b.title) is not None


def left_at(blocks: list[FocusBlock]) -> float:
    """这一轮离开是从什么时候开始的：末尾连续的空闲/锁屏块里最早的那个起点。
    末尾不是离开（手动 now 命令时最后一块是正在敲命令的终端），就取最后一块的起点。"""
    t = blocks[-1].start
    for b in reversed(blocks):
        if b.state == "active":
            break
        t = b.start
    return t


def exempt_targets(profile: dict | None) -> frozenset[str]:
    """画像里免疫力「高」的分心目标（比如用微信对齐需求、聊完马上回去的人的微信）：它们是生产工具。"""
    try:
        return frozenset(x["app"] for x in profile["tags"]["interrupters"]["evidence"]
                         if isinstance(x, dict) and x.get("immunity") == "高" and "app" in x)
    except Exception:  # noqa: BLE001  没画像、被手改坏了：当作没有豁免
        return frozenset()


def work_session(blocks: list[FocusBlock], oldest: float,
                 exempt: frozenset[str] = frozenset()) -> tuple[FocusBlock, int, list[FocusBlock]] | None:
    """离开前那一整段「连续做正事」：从离开那一刻往回走，跨过不同窗口（改不同文件、查不同网页）都算同一段；
    碰到离开电脑、或在分心目标里待了 ≥5 分钟（SESSION_BREAK），这一段就到头了。
    离开前那点分心（回了几分钟微信再走）不算中断，直接跳过。
    高免疫的分心目标（exempt）是生产工具：不截断这一段，但也不当断点、时长不算进正事；
    紧跟在正事后面的那段高免疫目标，会把这一段的结束时间往后推（漂移从离开它那一刻才开始算）。
    整段正事累计 ≥10 分钟才算数。返回（代表这一段的块, 这一段最后一块的下标, 这一段里的其他窗口）。
    代表块 = 最近一个待满 3 分钟的窗口（没有就取最久的那个），起点、终点、时长换成整段的。"""
    members: list[tuple[int, FocusBlock]] = []
    for i in range(len(blocks) - 2, -1, -1):          # 最后一块是「现在」
        b = blocks[i]
        if b.end < oldest:
            break
        if b.state != "active":
            if members:
                break                                  # 再往前是上一次离开之前的事了
            continue
        t = distraction_target(b.process, b.title)
        if t:
            if t in exempt:
                continue
            if members and b.end - b.start >= SESSION_BREAK:
                break
            continue
        members.append((i, b))
    total = sum(b.active_sec for _, b in members)
    if total < DEEP_FOCUS:
        return None
    pick_i, pick = next(((i, b) for i, b in members if b.active_sec >= PICK_MIN),
                        max(members, key=lambda m: m[1].active_sec))
    last_i, end = members[0][0], members[0][1].end
    for k in range(last_i + 1, len(blocks) - 1):
        x = blocks[k]
        if x.state != "active" or distraction_target(x.process, x.title) not in exempt:
            break
        last_i, end = k, x.end
    merged = replace(pick, start=members[-1][1].start, end=end, active_sec=total,
                     interruptions=[s for _, b in members for s in b.interruptions])
    others, seen = [], {pick.key}
    for _, b in members:                               # 由近到远，去重
        if b.is_focus and b.key not in seen:
            seen.add(b.key)
            others.append(b)
    return merged, last_i, others[:3][::-1]


def find_return_breakpoint(blocks: list[FocusBlock],
                           exempt: frozenset[str] = frozenset()) -> tuple[FocusBlock, int, list[FocusBlock]] | None:
    """回归提醒用的断点（和 recall 用的 find_breakpoint 不同）。L1 回归提醒、L2–L4 分级提醒都用它。
    第一步看「离开前连续做正事的那一整段」（work_session，2026-12-03）：
      在 VS Code 里轮流改 5 个文件、每个 6 分钟，或查 6 个网页、每个 5 分钟 —— 单个窗口都不满 10 分钟，
      但这确实是 30 分钟的正事，必须算。
    第二步（整段不够、或中间被长时间分心打断）退回按单个任务累计：
    从离开那一刻往回看，找最近一件「累计投入 ≥10 分钟」的正经工作。
      - 离开前刚好又回到了它（写代码 → 查资料 → 回代码写 3 分钟 → 去吃饭），它就是断点，
        时长按回看窗口里的累计算，不能因为「已经接上了」就闭嘴；
      - 沟通软件、视频网站再久也跳过，继续往前找（写代码 → 微信 12 分钟 → 吃饭：提醒写代码）；
      - 断点最后一次出现必须在离开前 90 分钟内，更早的事不硬拽回去。
    exempt = 画像里免疫力「高」的分心目标（见 work_session）。
    返回（合并了累计时长的断点块，这段工作最后一块的下标，同一段工作里的其他窗口）。"""
    if not blocks:
        return None
    oldest = left_at(blocks) - BREAKPOINT_MAX_AGE
    session = work_session(blocks, oldest, exempt)
    if session is not None:
        return session
    seen = set()
    for i in range(len(blocks) - 2, -1, -1):          # 最后一块是「现在」
        b = blocks[i]
        if b.end < oldest:
            break
        if b.state != "active" or b.key in seen or is_distraction(b):
            continue
        seen.add(b.key)
        same = [x for x in blocks[:i + 1] if x.key == b.key and x.end >= oldest]   # 只累计 90 分钟内的
        total = sum(x.active_sec for x in same)
        if total >= DEEP_FOCUS:
            merged = replace(b, start=same[0].start, active_sec=total,
                             interruptions=[s for x in same for s in x.interruptions])
            return merged, i, []
    return None


def detect_return_event(blocks: list[FocusBlock], now: float,
                        exempt: frozenset[str] = frozenset()) -> ReturnEvent | None:
    """在「重新开始敲键盘」的那一刻调用。有值得找回的断点、且离开够久才返回事件。"""
    found = find_return_breakpoint(blocks, exempt)
    if found is None:
        return None
    bp, i, session = found
    away = now - bp.end
    if away < AWAY_THRESHOLD:
        return None
    # 同一段连续工作里的其他窗口（改过的其他文件、查过的网页）优先；没有再取断点之前的专注块
    before = session or [b for b in blocks[:i] if b.is_focus and b.key != bp.key][-2:]
    after = [b for b in blocks[i + 1:] if b.is_focus or b.state != "active"]
    # 是谁把你拉走的：断点之后、离开电脑之前，第一个分心目标（中间路过的资源管理器之类不算）
    cut_by = None
    for b in blocks[i + 1:]:
        if b.state != "active":
            break
        if is_distraction(b):
            cut_by = b
            break
    return ReturnEvent(bp, before, after, away, cut_by)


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
    weak_fail_rate: float = 0.0        # 被它拉走后 15 分钟内没回到正事的比例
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
            # 画像按分心目标的显示名记账（「微信」「哔哩哔哩」），这里也必须用同一套名字，
            # 不能用浏览器进程名（「Edge」永远对不上「哔哩哔哩」）
            cut = distraction_target(ev.cut_by.process, ev.cut_by.title)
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
                                    f"{g.weak_fail_rate:.0%} 的情况 15 分钟内没回到正事")
    return info


def _minutes(sec: float) -> int:
    return max(1, round(sec / 60))


def _block_info(b: FocusBlock) -> dict:
    if b.state == "idle":
        return {"活动": "离开电脑（无键鼠操作）", "时长_分钟": _minutes(b.end - b.start)}
    if b.state == "no_window":
        return {"活动": "锁屏", "时长_分钟": _minutes(b.end - b.start)}
    from distractions import COMM_APPS
    comm = COMM_APPS.get(Path(b.process).stem.lower())
    # 聊天软件的窗口标题往往就是联系人姓名或群名：永远不上传，只说是哪个软件
    info = {"软件": comm or b.process, "窗口标题": "（聊天窗口，标题不上传）" if comm else b.title,
            "净投入_分钟": _minutes(b.active_sec)}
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
    ev = detect_return_event(blocks, now, exempt_targets(profile))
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
# 自动触发（Phase 5）：tracker 发现你回到电脑前，就在后台起一个子进程跑「auto --at 回归时刻」
# ---------------------------------------------------------------------------
REMINDER_LOG = Path(__file__).resolve().with_name("reminders.log")   # 含窗口标题，已被 *.log 忽略
LOG_MAX_BYTES = 200_000
LOOKBACK = 4 * 3600


def load_blocks_before(at: float, db_path: Path = DB_PATH) -> list[FocusBlock]:
    """只取「回归时刻之前」的轨迹。你回来时前台往往还是原来那个窗口，
    如果把回来之后的片段也算进去，断点会被当成「已经接上了」，助理就不会说话。"""
    conn = open_db(db_path)
    try:
        rows = load_segments(conn, at - LOOKBACK)
    finally:
        conn.close()
    segs = [Segment(s.start, min(s.end, at), s.state, s.process, s.title) for s in rows if s.start < at]
    # 睡眠醒来时没有「空闲」片段：补一个离开占位，代表「现在」，断点才能落在它前面
    if segs and at - segs[-1].end > 10:
        segs.append(Segment(segs[-1].end, at, "idle", "[空闲]", ""))
    # 中途放手读文档、看视频的空闲还给那个窗口，免得一段连续的正事被切成几截（2026-12-03 第三轮体检）
    return build_focus_blocks(absorb_passive(segs))


def append_log(line: str, path: Path = REMINDER_LOG) -> None:
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            # 超过上限：只保留最新的、总共不超过上限一半的那些行
            keep, size = [], 0
            for ln in reversed(path.read_text(encoding="utf-8").splitlines()):
                size += len(ln.encode("utf-8")) + 1
                if size > LOG_MAX_BYTES // 2:
                    break
                keep.append(ln)
            path.write_text("".join(ln + "\n" for ln in reversed(keep)), encoding="utf-8")
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass                        # 写不了日志也不影响提醒本身


# Windows 系统通知（toast）：右下角滑出、几秒后自动收起，不抢焦点、不等操作、静音。
# 零第三方依赖：调用系统自带的 Windows PowerShell，经 WinRT 接口发通知。
# 文字通过环境变量传入、用 CreateTextNode 写进 XML，标题里有什么特殊字符都不会被当成代码执行。
# 开着「请勿打扰 / 专注助手」时，系统会自动把它收进通知中心，不会弹出来。
TOAST_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$open = ''
$actions = ''
if ($env:WT_TOAST_URL) {
    # 点通知本身、或点「查看上下文」按钮：用默认浏览器打开本机工作台，定位到这条提醒
    $u = [System.Security.SecurityElement]::Escape($env:WT_TOAST_URL)
    $label = [System.Security.SecurityElement]::Escape($env:WT_TOAST_ACTION)
    $open = ' activationType="protocol" launch="' + $u + '"'
    $actions = '<actions><action content="' + $label + '" activationType="protocol" arguments="' + $u + '"/></actions>'
}
$x.LoadXml('<toast duration="short"' + $open + '><visual><binding template="ToastGeneric"><text></text><text></text></binding></visual>' + $actions + '<audio silent="true"/></toast>')
$t = $x.GetElementsByTagName('text')
[void]$t.Item(0).AppendChild($x.CreateTextNode($env:WT_TOAST_TITLE))
[void]$t.Item(1).AppendChild($x.CreateTextNode($env:WT_TOAST_BODY))
$n = [Windows.UI.Notifications.ToastNotification]::new($x)
$n.Tag = 'return'
$n.Group = 'WorkTrail'
$n.ExpirationTime = [DateTimeOffset]::Now.AddMinutes(30)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:WT_TOAST_APP).Show($n)
"""


def notify_toast(title: str, body: str, timeout: float = 15, url: str | None = None) -> bool:
    """发一条系统通知。成功返回 True；任何失败（非 Windows、PowerShell 被禁用、超时）都只返回 False。
    url：本机工作台地址（journal.ui_link）。有它时点通知、或点「查看上下文」按钮会打开工作台；
    这是用户主动点的，不算抢焦点。"""
    if os.name != "nt":
        return False
    try:
        encoded = base64.b64encode(TOAST_PS.encode("utf-16-le")).decode("ascii")
        env = {**os.environ, "WT_TOAST_TITLE": title, "WT_TOAST_BODY": body,
               "WT_TOAST_APP": TOAST_APP_ID, "WT_TOAST_URL": url or "", "WT_TOAST_ACTION": "查看上下文"}
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                            "-EncodedCommand", encoded],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=env, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def app_label(process: str) -> str:
    """进程名 → 用户熟悉的软件名（沟通软件用中文名）。"""
    return COMM_APPS.get(Path(process).stem.lower()) or friendly_app(process)


def window_info(b: FocusBlock, minutes: float | None = None) -> dict:
    """一个窗口的档案信息。聊天窗口的标题往往是联系人或群名：档案里也不留，只记是哪个软件。"""
    comm = Path(b.process).stem.lower() in COMM_APPS
    return {"process": b.process, "app": app_label(b.process),
            "title": "（聊天窗口）" if comm else b.title,
            "minutes": _minutes(b.active_sec if minutes is None else minutes)}


def return_event(ev: ReturnEvent, guard: Guard | None, msg: str, source: str, at: float) -> dict:
    """L1 回归提醒 → 档案事件（读档台用）。"""
    bp = ev.breakpoint
    task = main_title(bp.title) or app_label(bp.process)
    cut = distraction_target(ev.cut_by.process, ev.cut_by.title) if ev.cut_by is not None else None
    why = (f"你离开断点约 {_minutes(ev.away_sec)} 分钟后回到电脑前。"
           f"离开前在「{task}」上连续投入了 {_minutes(bp.active_sec)} 分钟")
    why += f"，是被{cut}拉走的。" if cut else "。"
    if guard is not None and guard.active:
        if guard.golden_span:
            why += f"此刻在你的黄金时段（{guard.golden_span}），还剩约 {guard.golden_left_min} 分钟。"
        if guard.weak_app:
            why += f"{guard.weak_app}是你平时进去不容易回来的软件。"
    steps = [f"{datetime.fromtimestamp(bp.end):%H:%M} 离开「{task}」"]
    for b in ev.after[:4]:
        if b.state != "active":
            steps.append(f"离开电脑 {_minutes(b.end - b.start)} 分钟")
        else:
            name = distraction_target(b.process, b.title) or app_label(b.process)
            steps.append(f"{name} {_minutes(b.active_sec)} 分钟")
    guarded = guard is not None and guard.active
    return {"kind": "remind", "level": 1, "at": at, "message": msg, "source": source,
            "title": "Work Trail · 护卫模式" if guarded else "Work Trail · 回归提醒",
            "why": why, "path": " → ".join(steps),
            "breakpoint": {**window_info(bp), "end": bp.end},
            "related": [window_info(b) for b in ev.before],
            "targets": [cut] if cut else [],
            "guard": guard.reasons if guarded else []}


def nudge_event(p: dict, msg: str, source: str, at: float) -> dict:
    """L2–L4 提醒 → 档案事件。p 是 levels.Guardian 给的 payload。"""
    level = p.get("level")
    task = main_title(p.get("task") or "") or app_label(p.get("process") or "")
    names = [n for n, _ in p.get("where") or []]
    if level == 4:
        why = (f"过去 40 分钟里，你从{'、'.join(names) or '分心目标'}回到正事 {p.get('trips', 3)} 次，"
               "每次都超过 1 分钟。来回切最耗神，所以先静音 1 小时。")
    elif level == 3:
        why = (f"你刚在「{task}」上专注了 {p.get('task_min')} 分钟，"
               + (f"此刻在你的黄金时段（{p['golden']}），" if p.get("golden") else "")
               + f"进了平时不容易抽身的{p.get('target')}已经 {p.get('stay_min')} 分钟。")
    else:
        where = "、".join(f"{n} {m} 分钟" for n, m in p.get("where") or []) or "别处"
        why = (f"你在「{task}」上投入了 {p.get('task_min')} 分钟，之后滑走了 {p.get('drift_min')} 分钟，"
               f"主要在{where}，此刻还在那里。")
    bp = None
    if p.get("task"):
        bp = {"process": p.get("process") or "", "app": app_label(p.get("process") or ""),
              "title": p.get("task"), "minutes": p.get("task_min"), "end": p.get("task_end")}
    return {"kind": "remind", "level": level, "at": at, "message": msg, "source": source,
            "title": NUDGE_TITLES.get(level, "Work Trail"), "why": why, "path": p.get("path"),
            "breakpoint": bp, "related": p.get("related") or [], "targets": names}


def auto_remind(at: float, offline: bool = False, db_path: Path = DB_PATH,
                profile_path: Path = PROFILE_PATH, log_path: Path = REMINDER_LOG,
                notify: bool = False) -> str | None:
    """回归那一刻的一次提醒：有深度工作断点就打印一张卡片并写进日志；没有就彻底静默（什么都不打印）。
    自动模式比手动 now 更严格：只为 ≥10 分钟的深度工作出声，零碎的小事不值得主动打扰。"""
    blocks = load_blocks_before(at, db_path)
    profile = load_profile(profile_path, at)
    ev = detect_return_event(blocks, at, exempt_targets(profile))
    if ev is None:
        return None
    guard = guard_for(ev, profile, at)
    result = decide(ev, offline, guard)
    remind = result["action"] == "remind"
    msg = enforce_length(result["message"], MAX_CHARS if remind else 20)
    source = result.get("_model", "")
    shown_guard = guard if remind else None
    show_card(msg, source, shown_guard)
    mode = f" · 护卫（{'、'.join(guard.reasons)}）" if shown_guard and shown_guard.active else ""
    append_log(f"{datetime.fromtimestamp(at):%Y-%m-%d %H:%M} | {source}{mode} | {msg}", log_path)
    event = journal.record(return_event(ev, shown_guard, msg, source, at), Path(log_path).with_suffix(".jsonl"))
    if notify:
        title = "Work Trail" + (f" · 护卫模式（{'、'.join(guard.reasons)}）" if mode else " · 回归提醒")
        notify_toast(title, msg, url=journal.ui_link(f"e={event['id']}"))
    return msg


# ---------------------------------------------------------------------------
# L2–L4 分级提醒（levels.py 判定，这里只负责「说成一句话 + 发通知 + 写日志」）
# ---------------------------------------------------------------------------
NUDGE_TITLES = {2: "Work Trail · 防漂提醒", 3: "Work Trail · 心流护卫", 4: "Work Trail · 专注熔断"}

NUDGE_PROMPT = f"""你是一个极度克制的工作助理，住在用户的电脑里。用户没有离开电脑，但注意力从一件正事上滑走了。
你会收到 JSON：正事（软件 + 窗口标题 + 累计投入分钟）、已经滑走多少分钟、这段时间主要花在哪些软件/网站上，
以及提醒级别：
- 级别 2（防漂）：温和地拉一下。语气是「如果杂事处理完了，可以切回来收个尾」，承认他可能在处理正经事。
- 级别 3（护卫）：此刻很值钱（黄金时段，或刚专注了很久），而他正待在一个自己平时很难抽身的软件/网站里。
  用半句话点出理由（黄金时段还剩多少分钟 / 刚专注了多久 / 这个软件他平时进去不容易回来），另外半句是回到正事的具体动作。

规则：只写一句话，35 个字左右，绝对不能超过 {MAX_CHARS} 个字符；可以把 Code.exe 说成 VS Code、msedge 说成 Edge；
正事用标题里最具体的部分（文件名、文档名）；像靠谱的搭档在帮他挡事，不说教、不恐吓、不用感叹号、不说「又」「总是」，
不寒暄，不用表情符号，不要写成需要用户回复的问句。
只输出一个 json 对象：{{"message": "……"}}"""


def nudge_offline(p: dict) -> str:
    task = main_title(p.get("task") or "") or friendly_app(p.get("process") or "")
    if len(task) > 16:
        task = task[:15] + "…"
    where = "、".join(name for name, _ in p.get("where") or []) or "别处"
    level = p.get("level")
    if level == 4:
        return (f"过去40分钟「{task}」被{where}打断了{p.get('trips', 3)}次。"
                f"别硬撑着来回切了，先把消息集中回完或歇会儿，我静音1小时。")
    if level == 3:
        why = (f"黄金时段还剩{p['golden_left_min']}分钟" if p.get("golden")
               else f"刚专注了{p.get('task_min')}分钟")
        return f"{why}，{p.get('target')}平时进去不容易回来，速战速决，接着做「{task}」。"
    return f"离开「{task}」{p.get('drift_min')}分钟了，杂事处理完的话，切回来收个尾。"


def nudge_message(p: dict, offline: bool = False) -> tuple[str, str]:
    """返回（提醒文字, 来源）。L4 用固定文案；L2/L3 先请 DeepSeek 措辞，失败退回本地模板。"""
    if p.get("level") == 4 or offline:
        return nudge_offline(p), "本地规则"
    ctx = {"提醒级别": p.get("level"),
           "正事": {"软件": p.get("process"), "窗口标题": p.get("task"), "累计投入_分钟": p.get("task_min")},
           "已经滑走_分钟": p.get("drift_min"),
           "这段时间主要在": [{"去处": n, "分钟": m} for n, m in p.get("where") or []]}
    if p.get("level") == 3:
        ctx["护卫理由"] = {"当前所在": p.get("target"), "已停留_分钟": p.get("stay_min"),
                       "被它拉走后15分钟内没回到正事的比例": p.get("fail_rate"),
                       "黄金时段": p.get("golden"), "黄金时段还剩_分钟": p.get("golden_left_min")}
    try:
        data = chat_json(NUDGE_PROMPT, "上下文（JSON）：\n" + json.dumps(ctx, ensure_ascii=False, indent=2),
                         max_tokens=150)
        msg = data.get("message")
        if not isinstance(msg, str) or not msg.strip():
            raise LLMUnavailable(f"模型输出字段不符合约定：{data}")
        return enforce_length(msg, MAX_CHARS), data.get("_model", "deepseek")
    except LLMUnavailable as exc:
        print(f"  （大模型不可用：{exc} → 使用本地规则）")
        return nudge_offline(p), "本地规则"


def nudge(p: dict, offline: bool = False, notify: bool = True, log_path: Path = REMINDER_LOG,
          at: float | None = None) -> str:
    level = p.get("level")
    msg, source = nudge_message(p, offline)
    title = NUDGE_TITLES.get(level, "Work Trail")
    print(f"\n┌{'─' * 56}┐\n  {msg}\n└{'─' * 56}┘\n  {title}，来源：{source}")
    append_log(f"{datetime.fromtimestamp(at or time.time()):%Y-%m-%d %H:%M} | L{level} · {source} | {msg}",
               log_path)
    event = journal.record(nudge_event(p, msg, source, at or time.time()), Path(log_path).with_suffix(".jsonl"))
    if notify:
        notify_toast(title, msg, url=journal.ui_link(f"e={event['id']}"))
    return msg


def demo_nudge(level: int) -> dict:
    """演示用（虚构数据）。"""
    base = {"task": "insights.py - demo-proj - Visual Studio Code", "process": "Code.exe", "task_min": 42}
    if level == 2:
        return {**base, "level": 2, "drift_min": 16, "where": [["微信", 11], ["哔哩哔哩", 3]]}
    if level == 3:
        return {**base, "level": 3, "drift_min": 6, "where": [["哔哩哔哩", 6]], "target": "哔哩哔哩",
                "stay_min": 5, "fail_rate": 0.5, "golden": "09:30-11:30", "golden_left_min": 40}
    return {**base, "level": 4, "trips": 4, "where": [["微信", 3], ["哔哩哔哩", 1]]}


def show_last(n: int, path: Path = REMINDER_LOG) -> None:
    if not path.exists():
        print("还没有自动提醒记录。tracker 运行时，你离开电脑 10 分钟以上再回来，就会出现在这里。")
        return
    lines = path.read_text(encoding="utf-8").splitlines()[-n:]
    print(f"===== 最近 {len(lines)} 条自动提醒 =====")
    for line in reversed(lines):
        print("  " + line)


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
    p_auto = sub.add_parser("auto", help="（tracker 自动调用）对某个回归时刻给一句提醒")
    p_auto.add_argument("--at", type=float, required=True, help="回归时刻（Unix 秒）")
    p_auto.add_argument("--offline", action="store_true", help="不调大模型，用本地规则")
    p_auto.add_argument("--no-notify", action="store_true", help="不发系统通知，只打印和写日志")
    p_nudge = sub.add_parser("nudge", help="（tracker 自动调用）L2–L4 分级提醒；--demo 2/3/4 用虚构数据演示")
    p_nudge.add_argument("--demo", type=int, choices=[2, 3, 4], help="用虚构数据演示某一级")
    p_nudge.add_argument("--offline", action="store_true", help="不调大模型，用本地模板")
    p_nudge.add_argument("--no-notify", action="store_true", help="不发系统通知，只打印和写日志")
    p_toast = sub.add_parser("toast-test", help="发一条测试通知，确认系统通知能正常显示")
    p_last = sub.add_parser("last", help="看最近几条自动提醒")
    p_last.add_argument("-n", type=int, default=5)
    args = parser.parse_args()

    if args.cmd == "last":
        show_last(args.n)
        return
    if args.cmd == "toast-test":
        ok = notify_toast("Work Trail · 测试通知", "能看到这条，说明回归提醒会出现在右下角。")
        print("已发送，请看屏幕右下角。" if ok else
              "发送失败：可能 PowerShell 被禁用，或系统通知被关闭（设置 → 系统 → 通知）。")
        return
    if args.cmd == "nudge":
        if args.demo:
            print(f"===== 演示 L{args.demo}（虚构数据，不写日志）=====")
            msg, source = nudge_message(demo_nudge(args.demo), args.offline)
            print(f"  {NUDGE_TITLES[args.demo]}：{msg}")
            print(f"  来源：{source}，{len(msg)} 字")
            if not args.no_notify:
                notify_toast(NUDGE_TITLES[args.demo], msg)
            return
        try:
            payload = json.loads(os.environ.get("WT_NUDGE", ""))
        except ValueError:
            sys.exit(EXIT_SILENT)
        nudge(payload, args.offline, notify=not args.no_notify)
        sys.exit(EXIT_SPOKE)
    if args.cmd == "auto":
        spoke = DB_PATH.exists() and auto_remind(args.at, args.offline, notify=not args.no_notify)
        # 退出码告诉 tracker 这次有没有真的出声：没出声不占冷却额度（tracker 用非阻塞的 poll() 读）
        sys.exit(EXIT_SPOKE if spoke else EXIT_SILENT)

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
