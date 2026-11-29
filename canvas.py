"""
今日切片（记忆演化画布 · Context Canvas）—— 把一天的专注块归总成一份极简 Markdown 日报。

日报内容：
    1. 投入最多的 3 件事
    2. 碎片化指数（哪个任务被打断最多、谁是最大打断源）
    3. 还没闭环的遗留断点
    4. Vibe Check：大模型用一两句话点评今天的工作状态

用法：
    python canvas.py today               # 用真实 timeline.db 生成今天的日报
    python canvas.py today --demo        # 用一整天的虚构数据演示
    python canvas.py today --offline     # 不调大模型，点评用本地规则
    python canvas.py today --dry-run     # 只打印「将要发给大模型的内容」，不联网
    python canvas.py today --date 2026-11-28   # 看指定某一天

纯后台、零打扰：只打印，不弹窗、不等输入。产品红线：只用进程名和标题，不碰截图、OCR、剪贴板。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from assistant import enforce_length, friendly_app, main_title
from insights import (DEEP_FOCUS, MIN_FOCUS, FocusBlock, Segment, build_focus_blocks,
                      fmt_dur, fmt_time, load_segments)
from llm import LLMUnavailable, chat_json, load_env
from tracker import DB_PATH, open_db

# 沟通/会议类软件：同一个软件里的所有聊天窗口归为一个「沟通」任务，也是主要的打断来源
COMM_APPS = {"weixin": "微信", "wechat": "微信", "qq": "QQ", "wxwork": "企业微信",
             "dingtalk": "钉钉", "feishu": "飞书", "lark": "飞书", "teams": "Teams",
             "ms-teams": "Teams", "slack": "Slack", "wemeetapp": "腾讯会议", "zoom": "Zoom"}
VIBE_MAX_CHARS = 60


def app_name(process: str) -> str:
    """进程名 → 用户熟悉的软件名（沟通类优先用 COMM_APPS 里的中文名）。"""
    return COMM_APPS.get(process.rsplit(".", 1)[0].lower()) or friendly_app(process)


# ---------------------------------------------------------------------------
# 任务归总
# ---------------------------------------------------------------------------
@dataclass
class Task:
    key: str
    name: str
    is_comm: bool
    blocks: list[FocusBlock] = field(default_factory=list)
    apps: Counter = field(default_factory=Counter)
    interrupters: Counter = field(default_factory=Counter)

    @property
    def active_sec(self) -> float:
        return sum(b.active_sec for b in self.blocks)

    @property
    def interruptions(self) -> int:
        """块内的短打断 + 每次「离开后又回来」（多段专注块之间的切换）。"""
        inner = sum(len(b.interruptions) for b in self.blocks)
        return inner + max(0, len(self.blocks) - 1)

    @property
    def first(self) -> float:
        return min(b.start for b in self.blocks)

    @property
    def last(self) -> float:
        return max(b.end for b in self.blocks)

    @property
    def main_app(self) -> str:
        return self.apps.most_common(1)[0][0]


def classify(b: FocusBlock) -> tuple[str, str, bool]:
    """块 → (任务键, 显示名, 是否沟通类)。"""
    stem = b.process.rsplit(".", 1)[0].lower()
    if stem in COMM_APPS:
        name = COMM_APPS[stem]
        return f"comm:{name}", f"{name}沟通", True
    title = main_title(b.title) or app_name(b.process)
    return f"work:{title.lower()}", title, False


def build_tasks(blocks: list[FocusBlock]) -> dict[str, Task]:
    tasks: dict[str, Task] = {}
    for i, b in enumerate(blocks):
        if b.state != "active":
            continue
        key, name, is_comm = classify(b)
        task = tasks.setdefault(key, Task(key, name, is_comm))
        task.blocks.append(b)
        task.apps[app_name(b.process)] += 1
        for s in b.interruptions:
            if s.state == "active":
                task.interrupters[app_name(s.process)] += 1
        # 这段工作结束后紧接着去沟通了 → 也算被它打断了一次
        if not is_comm and i + 1 < len(blocks) and blocks[i + 1].state == "active":
            ncomm = classify(blocks[i + 1])[2]
            if ncomm and i + 2 < len(blocks):          # 之后还有事，说明是中途被拉走
                task.interrupters[app_name(blocks[i + 1].process)] += 1
    return tasks


# ---------------------------------------------------------------------------
# 日报数据
# ---------------------------------------------------------------------------
@dataclass
class Leftover:
    task: Task
    stopped_at: float
    cut_by: str          # 被什么切走：「微信」「离开电脑」……


@dataclass
class DayReport:
    day: datetime
    blocks: list[FocusBlock]
    tasks: list[Task]                      # 按投入时长降序
    focus_sec: float
    away_sec: float
    frag_index: float                      # 每专注 1 小时被打断几次
    total_interruptions: int
    most_fragmented: Task | None
    interrupter_by_period: dict[str, Counter]
    leftovers: list[Leftover]
    ongoing: Task | None
    baseline: dict | None = None           # 「平时」：前 14 天有效工作日的中位数（habits.baseline_for）

    @property
    def work_tasks(self) -> list[Task]:
        return [t for t in self.tasks if not t.is_comm]


def _period(ts: float) -> str:
    h = datetime.fromtimestamp(ts).hour
    return "上午" if h < 12 else "下午" if h < 18 else "晚上"


def analyze(blocks: list[FocusBlock], day: datetime) -> DayReport:
    tasks_by_key = build_tasks(blocks)
    tasks = sorted(tasks_by_key.values(), key=lambda t: -t.active_sec)
    work = [t for t in tasks if not t.is_comm]

    focus_sec = sum(t.active_sec for t in work)
    away_sec = sum(b.end - b.start for b in blocks if b.state != "active")
    total_int = sum(t.interruptions for t in work)
    frag = total_int / (focus_sec / 3600) if focus_sec >= 600 else 0.0
    candidates = [t for t in work if t.active_sec >= DEEP_FOCUS and t.interruptions > 0]
    most_frag = max(candidates, key=lambda t: (t.interruptions, t.active_sec), default=None)

    # 打断源按时段统计：块内短打断 + 工作块之后紧跟的沟通块
    by_period: dict[str, Counter] = {}
    for i, b in enumerate(blocks):
        if b.state != "active":
            continue
        _, _, is_comm = classify(b)
        if not is_comm:
            for s in b.interruptions:
                if s.state == "active":
                    by_period.setdefault(_period(s.start), Counter())[app_name(s.process)] += 1
        elif i > 0 and blocks[i - 1].state == "active" and not classify(blocks[i - 1])[2] \
                and i + 1 < len(blocks):
            by_period.setdefault(_period(b.start), Counter())[app_name(b.process)] += 1

    # 遗留断点：投入 ≥10 分钟的工作任务，最后一段是被「打断」结束的（沟通/离开/零碎切换），且之后没再回来。
    # 主动切到另一件深度工作，视为有意收尾或搁置，不算遗留。最后一个块是「进行中」，不算遗留。
    last_active = next((b for b in reversed(blocks) if b.state == "active"), None)
    ongoing = tasks_by_key.get(classify(last_active)[0]) if last_active else None
    leftovers: list[Leftover] = []
    for t in work:
        if t.active_sec < DEEP_FOCUS or t is ongoing:
            continue
        last_block = max(t.blocks, key=lambda b: b.end)
        i = blocks.index(last_block)
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        if nxt is None:
            continue
        if nxt.state != "active":
            leftovers.append(Leftover(t, last_block.end, "离开电脑"))
            continue
        next_task = tasks_by_key[classify(nxt)[0]]
        # 主动切换 = 接下来去做的是另一件「当天投入 ≥10 分钟」的工作，且这次至少做了 1 分钟
        deliberate = (not next_task.is_comm and next_task.active_sec >= DEEP_FOCUS
                      and nxt.active_sec >= MIN_FOCUS)
        if not deliberate:
            leftovers.append(Leftover(t, last_block.end, app_name(nxt.process)))
    leftovers.sort(key=lambda l: -l.stopped_at)

    return DayReport(day, blocks, tasks, focus_sec, away_sec, frag, total_int, most_frag,
                     by_period, leftovers, ongoing)


# ---------------------------------------------------------------------------
# Vibe Check（大模型点评，失败退回本地规则）
# ---------------------------------------------------------------------------
VIBE_SYSTEM = f"""你是一个说话极简、眼光很准的工作搭档。用户会给你他今天的工作轨迹统计（只有软件名、窗口标题和时长，没有屏幕内容）。
请用一两句话点评他今天的工作状态，总共不超过 {VIBE_MAX_CHARS} 个字。

要求：
- 具体：点出最主要的投入，以及最明显的问题或亮点（如某个时段被某个软件频繁打断、有任务被打断后没收尾）。
- 诚实：数据不好就直说，不要客套、不要鸡汤、不要表情符号、不要「加油」。
- 只根据给出的数据说话，不要编造标题里看不出来的细节。
- 如果数据里有「平时_」开头的字段，可以拿今天和平时比（如「比平时碎得多」）；没有就不要提平时。
- 参考语气：「今天写代码很专注，但下午被微信打断太多。」

只输出一个 json 对象，不要任何其他文字，格式：{{"vibe": "……"}}"""


def vibe_payload(r: DayReport) -> dict:
    """发给大模型的数据：只有任务名、软件名、分钟数和次数。不含路径、不含具体时间点。"""
    def m(sec: float) -> int:
        return round(sec / 60)
    return {
        "专注总时长_分钟": m(r.focus_sec),
        "离开电脑_分钟": m(r.away_sec),
        "投入最多的任务": [{"任务": t.name, "软件": t.main_app, "投入_分钟": m(t.active_sec),
                      "被打断_次": t.interruptions} for t in r.work_tasks[:3]],
        "沟通类总时长_分钟": m(sum(t.active_sec for t in r.tasks if t.is_comm)),
        "碎片化指数_每小时被打断次数": round(r.frag_index, 1),
        "打断来源_按时段": {p: dict(c.most_common(3)) for p, c in r.interrupter_by_period.items()},
        "被打断后没收尾的任务": [l.task.name for l in r.leftovers],
        **({"平时_专注总时长_分钟": m(r.baseline["focus_sec"]),
            "平时_碎片化指数": r.baseline["frag_index"]} if r.baseline else {}),
    }


def offline_vibe(r: DayReport) -> str:
    if not r.work_tasks:
        return "今天还没有成块的专注工作。"
    top = r.work_tasks[0]
    head = f"今天主要投入在{top.name}（{fmt_dur(top.active_sec)}）"
    periods = {p: sum(c.values()) for p, c in r.interrupter_by_period.items()}
    total = sum(periods.values())
    if periods:
        p = max(periods, key=periods.get)
        # 打断很多，或者明显集中在某个时段（≥ 5 次且占六成以上）→ 点出来
        if _level(r.frag_index) == "高" or (periods[p] >= 5 and periods[p] / total >= 0.6):
            src = r.interrupter_by_period[p].most_common(1)[0][0]
            return f"{head}，但{p}被{src}打断太多。"
    if r.leftovers:
        return f"{head}，还有 {len(r.leftovers)} 件事被打断后没收尾。"
    return f"{head}，整体节奏很稳。"


def get_vibe(r: DayReport, offline: bool) -> tuple[str, str]:
    if not offline:
        try:
            data = chat_json(VIBE_SYSTEM, "今日工作统计（JSON）：\n" +
                             json.dumps(vibe_payload(r), ensure_ascii=False, indent=2), max_tokens=200)
            text = data.get("vibe")
            if isinstance(text, str) and text.strip():
                return enforce_length(text, VIBE_MAX_CHARS), data.get("_model", "")
            raise LLMUnavailable(f"模型输出字段不符合约定：{data}")
        except LLMUnavailable as exc:
            print(f"（大模型不可用：{exc} → 点评使用本地规则）", file=sys.stderr)
    return offline_vibe(r), "本地规则"


# ---------------------------------------------------------------------------
# Markdown 排版
# ---------------------------------------------------------------------------
WEEKDAYS = "一二三四五六日"


def _level(frag: float) -> str:
    frag = round(frag, 1)          # 和页面上显示的数字保持一致，避免「4.0（中）」这种矛盾
    return "低" if frag < 2 else "中" if frag < 4 else "高"


def baseline_text(frag: float, b: dict) -> str:
    usual, today = b["frag_index"], round(frag, 1)
    head = f"过去 {b['days']} 个工作日的中位数是 {usual:.1f}"
    if usual <= 0:
        return head + "。"
    ratio = today / usual
    if ratio >= 1.5:
        return f"{head}，今天是平时的 **{ratio:.1f} 倍**"
    if ratio <= 0.67:
        return f"{head}，今天比平时专注得多"
    return f"{head}，今天和平时差不多"


def render_markdown(r: DayReport, vibe: str, vibe_source: str) -> str:
    d = r.day
    lines = [f"# 今日切片 · {d:%Y-%m-%d} 周{WEEKDAYS[d.weekday()]}", ""]
    if not r.tasks:
        return "\n".join(lines + ["> 今天还没有记录。先运行 `python tracker.py run` 吧。"])

    start, end = r.blocks[0].start, r.blocks[-1].end
    usual = f"（平时 {fmt_dur(r.baseline['focus_sec'])}）" if r.baseline else ""
    lines += [f"> {fmt_time(start)} – {fmt_time(end)} · 专注 {fmt_dur(r.focus_sec)}{usual} · "
              f"离开电脑 {fmt_dur(r.away_sec)} · {len(r.work_tasks)} 个工作任务", ""]

    # 1. Top 3
    lines += ["## 投入最多的 3 件事", "",
              "| # | 任务 | 软件 | 投入 | 时段 | 被打断 |",
              "|:-:|------|------|-----:|------|-----:|"]
    for i, t in enumerate(r.work_tasks[:3], 1):
        lines.append(f"| {i} | **{t.name}** | {t.main_app} | {fmt_dur(t.active_sec)} | "
                     f"{fmt_time(t.first)}–{fmt_time(t.last)} | {t.interruptions} 次 |")
    comm_sec = sum(t.active_sec for t in r.tasks if t.is_comm)
    if comm_sec:
        lines += ["", f"另有沟通 {fmt_dur(comm_sec)}（" +
                  "、".join(f"{t.name.removesuffix('沟通')} {fmt_dur(t.active_sec)}"
                           for t in r.tasks if t.is_comm) + "）。"]

    # 2. 碎片化
    lines += ["", "## 碎片化指数", ""]
    if r.focus_sec >= 600:
        per = f"平均每专注 {fmt_dur(3600 / r.frag_index)} 被打断一次" if r.frag_index else "全天没有被打断"
        lines.append(f"- 今日指数：**{r.frag_index:.1f} 次/小时**（{_level(r.frag_index)}）— {per}")
        if r.baseline:
            lines.append(f"- 对比平时：{baseline_text(r.frag_index, r.baseline)}")
    if r.most_fragmented:
        t = r.most_fragmented
        who = "、".join(f"{a} {n} 次" for a, n in t.interrupters.most_common(3))
        lines.append(f"- 最碎的任务：**{t.name}**，被打断 {t.interruptions} 次" + (f"（{who}）" if who else ""))
    total_src = Counter()
    for c in r.interrupter_by_period.values():
        total_src.update(c)
    if total_src:
        src, n = total_src.most_common(1)[0]
        split = " · ".join(f"{p} {c[src]} 次" for p in ("上午", "下午", "晚上")
                           if (c := r.interrupter_by_period.get(p)) and c[src])
        lines.append(f"- 最大打断源：**{src}** {n} 次（{split}）")

    # 3. 遗留断点
    lines += ["", "## 遗留断点", ""]
    if r.leftovers:
        for l in r.leftovers:
            how = "离开电脑" if l.cut_by == "离开电脑" else f"被{l.cut_by}切走"
            lines.append(f"- [ ] **{l.task.name}**（{l.task.main_app}）— 投入 {fmt_dur(l.task.active_sec)}，"
                         f"{fmt_time(l.stopped_at)} {how}后没再回来")
    else:
        lines.append("- 没有被打断后搁置的任务。")
    if r.ongoing and not r.ongoing.is_comm:
        lines.append(f"- 进行中：**{r.ongoing.name}**（{r.ongoing.main_app}）")

    # 4. Vibe Check
    lines += ["", "## Vibe Check", "", f"> {vibe}", f"> —— {vibe_source}"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 演示数据：虚构的一整天
# ---------------------------------------------------------------------------
def demo_day(day: datetime) -> list[Segment]:
    """虚构一天：上午写代码较专注，午饭后被微信频繁打断，几件事被打断后没收尾。"""
    W = ("Weixin.exe", "项目群")
    plan: list[tuple] = [
        # (分钟, 进程, 标题, 中途被打断的次数)
        (10, *W, 0),
        (20, "msedge.exe", "专注块聚合算法 - 讨论记录 - Microsoft Edge", 0),
        (70, "Code.exe", "insights.py - vibecoding项目 - Visual Studio Code", 2),
        (15, "chrome.exe", "sqlite3 — DB-API 2.0 interface - Python 3.12 文档 - Google Chrome", 0),
        (45, "Code.exe", "tracker.py - vibecoding项目 - Visual Studio Code", 1),
        (8, *W, 0),
        (72, "idle", "", 0),                                                   # 午饭
        (25, "Code.exe", "tracker.py - vibecoding项目 - Visual Studio Code", 4),
        (6, "Weixin.exe", "张三", 0),
        (40, "Code.exe", "canvas.py - vibecoding项目 - Visual Studio Code", 5),
        (50, "wemeetapp.exe", "周例会 - 腾讯会议", 0),
        (4, *W, 0),
        (12, "chrome.exe", "Chat Completions - DeepSeek API Docs - Google Chrome", 0),
        (35, "Code.exe", "llm.py - vibecoding项目 - Visual Studio Code", 3),
        (12, *W, 0),
        (18, "EXCEL.EXE", "11月报销单.xlsx - Excel", 1),
        (20, "idle", "", 0),
        (30, "Code.exe", "canvas.py - vibecoding项目 - Visual Studio Code", 1),
        (3, *W, 0),
        (2, "Code.exe", "canvas.py - vibecoding项目 - Visual Studio Code", 0),
    ]
    t = day.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    segs: list[Segment] = []
    for minutes, proc, title, n_int in plan:
        state = "idle" if proc == "idle" else "active"
        name = "[空闲]" if state == "idle" else proc
        total = minutes * 60
        if n_int == 0:
            segs.append(Segment(t, t + total, state, name, title))
            t += total
            continue
        # 把这段工作均分，中间插入 n 次 30~50 秒的微信打断（下午那段偶尔是浏览器）
        piece = (total - n_int * 40) / (n_int + 1)
        for k in range(n_int + 1):
            segs.append(Segment(t, t + piece, state, name, title))
            t += piece
            if k < n_int:
                ip = ("chrome.exe", "新标签页") if (n_int >= 5 and k == 2) else W
                segs.append(Segment(t, t + 40, "active", *ip))
                t += 40
    return segs


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def load_day(day: datetime) -> list[Segment]:
    if not DB_PATH.exists():
        return []
    start = day.timestamp()
    end = (day + timedelta(days=1)).timestamp()
    conn = open_db()
    try:
        segs = [s for s in load_segments(conn, start) if s.start < end]
    finally:
        conn.close()
    # 跨零点的片段裁到当天范围内
    return [Segment(max(s.start, start), min(s.end, end), s.state, s.process, s.title) for s in segs]


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    load_env()

    parser = argparse.ArgumentParser(description="今日切片：一天的工作轨迹日报")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("today", help="生成日报")
    p.add_argument("--demo", action="store_true", help="用虚构的一整天演示")
    p.add_argument("--offline", action="store_true", help="点评不调大模型，用本地规则")
    p.add_argument("--dry-run", action="store_true", help="只打印发给大模型的内容，不联网")
    p.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD，默认今天")
    args = parser.parse_args()

    if args.date:
        day = datetime.strptime(args.date, "%Y-%m-%d")
    else:
        day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    segs = demo_day(day) if args.demo else load_day(day)
    report = analyze(build_focus_blocks(segs), day)
    try:
        from habits import baseline_for          # 放在这里导入：画像模块出任何问题都不影响日报
        report.baseline = baseline_for(day, demo=args.demo)
    except Exception as exc:  # noqa: BLE001
        print(f"（平时基线计算失败，已跳过：{exc!r}）", file=sys.stderr)

    if args.dry_run:
        print("===== 将要发给大模型的内容（system 提示词省略）=====")
        print(json.dumps(vibe_payload(report), ensure_ascii=False, indent=2))
        return
    vibe, source = get_vibe(report, args.offline) if report.tasks else ("", "")
    print(render_markdown(report, vibe, source))


if __name__ == "__main__":
    main()
