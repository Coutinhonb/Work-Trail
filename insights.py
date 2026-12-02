"""
Phase 2 —— 消费层：把原始窗口片段聚合成「专注块」，回答「我刚才在干什么」。

核心概念：
    片段（Segment）  = tracker 落库的一行：某个窗口连续停留了多久。
    专注块（Block）  = 围绕同一件事的一段时间。中途临时切走（回微信、查个资料）
                       且在 INTERRUPT_TOLERANCE 内回来了，算作这个块里的一次「打断」，
                       不会把专注块切开。

用法：
    python insights.py recall              # 回过神了：我刚才在干嘛？
    python insights.py blocks              # 最近 8 小时的专注块时间线
    python insights.py blocks --hours 24
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from distractions import target as distraction_target
from title_rules import REDACTED, is_private
from tracker import DB_PATH, LOCK_NAME, LOCK_PROCESSES, PASSIVE_MAX, open_db

INTERRUPT_TOLERANCE = 120.0  # 离开不超过 2 分钟又回来 → 算同一个专注块里的一次打断
MIN_FOCUS = 60.0             # 净投入 ≥ 1 分钟才算一个有意义的专注块，否则算零碎切换
DEEP_FOCUS = 600.0           # 净投入 ≥ 10 分钟 → 「深度工作」，最值得被找回的断点


@dataclass
class Segment:
    start: float
    end: float
    state: str
    process: str
    title: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def key(self) -> tuple:
        return (self.state, self.process, self.title)


@dataclass
class FocusBlock:
    state: str
    process: str
    title: str
    start: float
    end: float
    active_sec: float                                  # 真正花在这件事上的时间
    interruptions: list[Segment] = field(default_factory=list)

    @classmethod
    def from_segment(cls, seg: Segment) -> "FocusBlock":
        return cls(seg.state, seg.process, seg.title, seg.start, seg.end, seg.duration)

    @property
    def key(self) -> tuple:
        return (self.state, self.process, self.title)

    @property
    def interrupted_sec(self) -> float:
        return sum(s.duration for s in self.interruptions)

    @property
    def is_focus(self) -> bool:
        return self.state == "active" and self.active_sec >= MIN_FOCUS

    @property
    def is_deep(self) -> bool:
        return self.state == "active" and self.active_sec >= DEEP_FOCUS

    def absorb(self, seg: Segment, interruptions: list[Segment]) -> None:
        self.interruptions.extend(interruptions)
        self.end = max(self.end, seg.end)
        self.active_sec += seg.duration


# ---------------------------------------------------------------------------
# 「只看不动手」：放手看视频、读文档时键鼠很久没动，被记成了空闲，其实人一直在
# ---------------------------------------------------------------------------
def same_thing(a: Segment, b: Segment) -> bool:
    """空闲前后是不是「同一件事」：同一个窗口；或者命中同一个分心目标
    （B 站自动连播换了下一集，标题变了，但都是哔哩哔哩）。"""
    if a.key == b.key:
        return True
    t = distraction_target(a.process, a.title)
    return t is not None and t == distraction_target(b.process, b.title)


def absorb_passive(segments: list[Segment], passive_max: float = PASSIVE_MAX) -> list[Segment]:
    """把「只看不动手」的空闲还给那个窗口，口径和 tracker._just_watching 一致：
    这一轮离开里只有空闲（没锁屏、没睡眠）、不到 30 分钟、前后是同一件事 → 这段时间算在那个窗口上。
    只给 L1 找断点、L2–L4 判定用；日报和画像照旧把它记成空闲。不修改传入的片段。"""
    out: list[Segment] = []
    i, n = 0, len(segments)
    while i < n:
        s = segments[i]
        if s.state == "active" or not out or out[-1].state != "active":
            out.append(s)
            i += 1
            continue
        j = i
        while j < n and segments[j].state != "active":
            j += 1
        away = segments[i:j]
        prev = out[-1]
        if (j < n and all(x.state == "idle" for x in away)
                and away[-1].end - away[0].start < passive_max and same_thing(prev, segments[j])):
            out.extend(Segment(x.start, x.end, "active", prev.process, prev.title) for x in away)
        else:
            out.extend(away)
        i = j
    return out


# ---------------------------------------------------------------------------
# 聚合算法
# ---------------------------------------------------------------------------
def build_focus_blocks(segments: list[Segment],
                       tolerance: float = INTERRUPT_TOLERANCE) -> list[FocusBlock]:
    """按时间顺序把片段聚合成专注块。

    思路：短片段（< tolerance）先「挂起」，暂时不知道它是一次打断还是新工作的开始；
    如果之后在 tolerance 时间内回到了上一个专注块，挂起的片段全部算作它的打断；
    如果没回去，再在挂起片段内部做合并（「最外层的回归」优先），其余落定为零碎块。
    挂起期间不提前下结论，避免 A → 微信 → 网页 → 微信 → A 被中间那次「回到微信」截胡。
    """
    blocks: list[FocusBlock] = []
    pending: list[Segment] = []

    def settle(items: list[Segment]) -> None:
        i = 0
        while i < len(items):
            p = items[i]
            last = blocks[-1] if blocks else None
            if last and last.key == p.key and p.start - last.end <= tolerance:
                last.absorb(p, [])
                i += 1
                continue
            blk = FocusBlock.from_segment(p)
            blocks.append(blk)
            j = i + 1
            # 向后找：在 tolerance 内又回到了同一件事 → 中间的都是打断
            while True:
                back = next((k for k in range(j, len(items))
                             if items[k].key == blk.key and items[k].start - blk.end <= tolerance),
                            None)
                if back is None:
                    break
                blk.absorb(items[back], items[j:back])
                j = back + 1
            i = j

    for seg in segments:
        # 1. 太久远的挂起片段不可能再被当作打断了，先落定
        stale = 0
        while stale < len(pending) and seg.start - pending[stale].end > tolerance:
            stale += 1
        if stale:
            settle(pending[:stale])
            pending = pending[stale:]

        # 2. 回到了上一个专注块：挂起的全部算打断
        last = blocks[-1] if blocks else None
        if last and last.key == seg.key and seg.start - last.end <= tolerance:
            last.absorb(seg, pending)
            pending = []
            continue

        # 3. 短片段：先挂起观察
        if seg.duration < tolerance:
            pending.append(seg)
            continue

        # 4. 长片段：落定挂起的片段（含它自己，可能正好是回到了挂起中的某件事）
        settle(pending + [seg])
        pending = []

    settle(pending)
    return blocks


def load_segments(conn, since_ts: float) -> list[Segment]:
    rows = conn.execute(
        "SELECT start_ts, end_ts, state, process_name, title_key FROM activities "
        "WHERE end_ts >= ? ORDER BY start_ts", (since_ts,)).fetchall()
    return rows_to_segments(rows)


def rows_to_segments(rows) -> list[Segment]:
    """数据库行 → Segment。2026-12-03 之前的旧数据里，锁屏界面被记成了「在用 LockApp.exe」，
    读出来时统一改成离开，日报、画像、助理看到的都是修正后的样子。"""
    segs = [Segment(*r) for r in rows]
    for s in segs:
        if s.state == "active" and s.process.lower() in LOCK_PROCESSES:
            s.state, s.process, s.title = "no_window", LOCK_NAME, ""
        elif s.title != REDACTED and is_private(s.title):
            s.title = REDACTED          # 脱敏规则上线前的旧数据、或之后新加的敏感词：读出来时也遮住
    return segs


# ---------------------------------------------------------------------------
# 「我刚才在干嘛」
# ---------------------------------------------------------------------------
def find_breakpoint(blocks: list[FocusBlock]) -> FocusBlock | None:
    """断点 = 当前所在块之前，最近一个深度工作块，且之后没有再回到它。
    整段历史里压根没有深度工作时，才退而求其次找最近一个普通专注块。
    （如果深度工作已经被你接上了，就没有断点——不能把中途那次群聊当成断点。）"""
    history = blocks[:-1]  # 最后一块是「现在」（通常就是正在敲 recall 命令的终端）
    has_deep = any(b.is_deep for b in history)
    for i in range(len(history) - 1, -1, -1):
        b = history[i]
        if (b.is_deep if has_deep else b.is_focus) and \
                all(later.key != b.key for later in blocks[i + 1:]):
            return b
    return None


def fmt_dur(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}小时{m}分"
    if m:
        return f"{m}分{s:02d}秒" if m < 10 else f"{m}分"
    return f"{s}秒"


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def describe(b: FocusBlock) -> str:
    if b.state == "idle":
        return "[离开电脑]"
    if b.state == "no_window":
        return "[锁屏/无窗口]"
    return f"{b.process} | {b.title}"


def interruption_summary(b: FocusBlock) -> str:
    if not b.interruptions:
        return ""
    counts = Counter(s.process for s in b.interruptions)
    who = "，".join(f"{p}×{n}" for p, n in counts.most_common(3))
    return f"期间被打断 {len(b.interruptions)} 次，共 {fmt_dur(b.interrupted_sec)}（{who}）"


def render_recall(blocks: list[FocusBlock], limit: int = 3) -> str:
    if not blocks:
        return "最近没有记录。tracker 在运行吗？（python tracker.py run）"
    lines = ["", "===== 你刚才在干什么？=====",
             f"现在：{describe(blocks[-1])}（从 {fmt_time(blocks[-1].start)} 开始）", ""]

    bp = find_breakpoint(blocks)
    if bp:
        idx = blocks.index(bp)
        nxt = blocks[idx + 1]
        lines += [f"→ 断点：{fmt_time(bp.start)}-{fmt_time(bp.end)} 你在 {describe(bp)}",
                  f"  投入了 {fmt_dur(bp.active_sec)}"
                  + (f"，{interruption_summary(bp)}" if bp.interruptions else ""),
                  f"  {fmt_time(nxt.start)} 切到了 {describe(nxt)}，之后就没再回去。", ""]

    recent = [b for b in blocks[:-1] if b.is_focus or b.state == "idle"][-limit:]
    if recent:
        lines.append("最近做过的事（由近到远）：")
        for b in reversed(recent):
            mark = "  ← 断点" if b is bp else ""
            lines.append(f"  {fmt_time(b.start)}-{fmt_time(b.end)}  {fmt_dur(b.active_sec):>8}  "
                         f"{describe(b)}{mark}")
    return "\n".join(lines)


def render_blocks(blocks: list[FocusBlock]) -> str:
    lines = ["", f"===== 专注块时间线（共 {sum(b.is_focus for b in blocks)} 个专注块）====="]
    minor: list[FocusBlock] = []

    def flush_minor():
        if minor:
            lines.append(f"  {fmt_time(minor[0].start)}-{fmt_time(minor[-1].end)}  "
                         f"{fmt_dur(sum(b.active_sec for b in minor)):>8}  "
                         f"· 零碎切换 {len(minor)} 次")
            minor.clear()

    for b in blocks:
        if b.is_focus or b.state != "active":
            flush_minor()
            tag = "★" if b.is_deep else " "
            lines.append(f"{tag} {fmt_time(b.start)}-{fmt_time(b.end)}  {fmt_dur(b.active_sec):>8}  "
                         f"{describe(b)}")
            if b.interruptions:
                lines.append(f"      {interruption_summary(b)}")
        else:
            minor.append(b)
    flush_minor()
    lines.append("\n★ = 深度工作（≥ 10 分钟）")
    return "\n".join(lines)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="工作轨迹聚合与回忆")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_recall = sub.add_parser("recall", help="我刚才在干嘛？")
    p_recall.add_argument("--hours", type=float, default=2)
    p_blocks = sub.add_parser("blocks", help="专注块时间线")
    p_blocks.add_argument("--hours", type=float, default=8)
    args = parser.parse_args()

    if not DB_PATH.exists():
        print("还没有数据库，请先运行：python tracker.py run")
        return
    conn = open_db()
    blocks = build_focus_blocks(load_segments(conn, time.time() - args.hours * 3600))
    conn.close()
    print(render_recall(blocks) if args.cmd == "recall" else render_blocks(blocks))


if __name__ == "__main__":
    main()
