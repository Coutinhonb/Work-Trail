"""
Phase 3 —— 长期偏好画像（Long-term Profile）：从过去 28 天的轨迹里沉淀你的工作习惯。

三个标签，全部由本地统计算出、用固定模板写成文字（可测试、不会编造）：
    1. 黄金专注时段      —— 哪个时间段最稳定地在深度工作
    2. 打扰源免疫力      —— 谁打断你最多、被它拉走后有多大比例 15 分钟内回不到任何正事
    3. 项目关联图谱      —— 主力项目，以及做这个项目时常穿插使用哪些软件
大模型（DeepSeek）每次只写最上面一句「画像总结」，失败就用本地规则，绝不阻塞。

用法：
    python habits.py build              # 萃取画像，写入 profile.json
    python habits.py build --offline    # 总结不调大模型
    python habits.py build --dry-run    # 只打印「将要发给大模型的内容」，不联网、不写文件
    python habits.py build --demo       # 用 3 周虚构数据演示（写入 profile.demo.json）
    python habits.py show               # 把画像渲染成 Markdown 打印出来
    python habits.py show --demo

自动触发：tracker.py 运行时每小时看一眼 profile.json 的时间戳，过期了就在后台起一个
无窗口、最低优先级的子进程跑 build（画像就绪后每 7 天一次，采集中每天一次）。

手动修正：用编辑器打开 profile.json，改写某个标签的 "text"，并把它的 "locked" 改成 true。
之后的重建会原样保留这个标签。想让它恢复自动，把 "locked" 改回 false 即可。

隐私：profile.json 与 timeline.db 同级隐私，已在 .gitignore 中忽略。
纯后台、零打扰：只打印，不弹窗、不等输入。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from assistant import enforce_length
from canvas import DayReport, analyze, app_name, classify
from distractions import target as distraction_target
from insights import DEEP_FOCUS, FocusBlock, Segment, build_focus_blocks, rows_to_segments
from llm import LLMUnavailable, chat_json, load_env
from tracker import DB_PATH, open_db

ROOT = Path(__file__).resolve().parent
PROFILE_PATH = ROOT / "profile.json"
DEMO_PROFILE_PATH = ROOT / "profile.demo.json"
FORMAT_VERSION = 1

WINDOW_DAYS = 28            # 画像只看最近 28 天：旧习惯自然滑出窗口，这就是「衰减」
BASELINE_DAYS = 14          # 日报里「平时」的口径：前 14 天
MIN_DAYS = 3                # 有效工作日不足 3 天：不下结论、不调大模型
VALID_DAY_FOCUS = 3600.0    # 当天专注 ≥ 1 小时才算一个「有效工作日」
BIN_SEC = 1800              # 黄金时段按半小时分桶
GOLDEN_HIT_SEC = 15 * 60    # 某天某个半小时里深度工作 ≥ 15 分钟，记为「这天这段在深度工作」
GOLDEN_HIT_RATE = 0.5       # 一半以上的有效天都如此，才算稳定的黄金时段
COMPANION_GAP = 30 * 60     # 两段同项目编辑之间 30 分钟内用过的软件，算这个项目的「搭配软件」
ESCAPE_WINDOW = 15 * 60     # 被分心目标拉走后，15 分钟内回到任何正事 = 抽身成功（和 L2 防漂的 15 分钟同一口径）
MIN_EXITS = 3               # 被某个软件拉走 ≥ 3 次，才计算它的闭环失败率
REBUILD_READY_DAYS = 7      # 画像就绪后多久重建一次
REBUILD_COLLECTING_DAYS = 1 # 采集中每天检查一次，凑够天数就尽快出画像
SUMMARY_MAX_CHARS = 60

# 编辑器标题格式：VS Code 系「文件 - 项目 - 软件」；JetBrains 系「项目 – 文件」
VSCODE_LIKE = {"code", "code - insiders", "cursor", "windsurf", "trae", "vscodium"}
JETBRAINS = {"pycharm64", "idea64", "webstorm64", "goland64", "clion64", "rider64",
             "phpstorm64", "datagrip64", "rustrover64"}

TAG_NAMES = {"golden_hours": "黄金专注时段", "interrupters": "打扰源免疫力",
             "projects": "项目关联图谱"}


# ---------------------------------------------------------------------------
# 按天整理数据（每天从原始 activities 现算，不缓存日报）
# ---------------------------------------------------------------------------
@dataclass
class DayData:
    day: datetime
    blocks: list[FocusBlock]
    report: DayReport

    @property
    def valid(self) -> bool:
        return self.report.focus_sec >= VALID_DAY_FOCUS


def make_day(day: datetime, segs: list[Segment]) -> DayData:
    blocks = build_focus_blocks(segs)
    return DayData(day, blocks, analyze(blocks, day))


def midnight(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def load_days(first_day: datetime, n_days: int, db_path: Path = DB_PATH) -> list[DayData]:
    """从数据库读 [first_day, first_day + n_days) 的片段，按天切开（跨零点的片段裁到各自那天）。"""
    if n_days <= 0 or not Path(db_path).exists():
        return []
    start = first_day.timestamp()
    end = (first_day + timedelta(days=n_days)).timestamp()
    conn = open_db(db_path)
    try:
        rows = conn.execute(
            "SELECT start_ts, end_ts, state, process_name, title_key FROM activities "
            "WHERE end_ts >= ? AND start_ts < ? ORDER BY start_ts", (start, end)).fetchall()
    finally:
        conn.close()
    segs = rows_to_segments(rows)
    days = []
    for i in range(n_days):
        day = first_day + timedelta(days=i)
        lo, hi = day.timestamp(), (day + timedelta(days=1)).timestamp()
        clipped = [Segment(max(s.start, lo), min(s.end, hi), s.state, s.process, s.title)
                   for s in segs if s.end > lo and s.start < hi]
        if clipped:
            days.append(make_day(day, clipped))
    return days


# ---------------------------------------------------------------------------
# 标签一：黄金专注时段
# ---------------------------------------------------------------------------
def _hhmm(bin_idx: int) -> str:
    m = bin_idx * BIN_SEC // 60
    return f"{m // 60:02d}:{m % 60:02d}"


def deep_seconds_by_bin(d: DayData) -> list[float]:
    """这一天每个半小时里有多少秒在做深度工作（只算工作任务的深度块，按净投入比例分摊）。"""
    per = [0.0] * 48
    base = d.day.timestamp()
    for b in d.blocks:
        if not b.is_deep or classify(b)[2]:
            continue
        span = b.end - b.start
        ratio = b.active_sec / span if span > 0 else 0.0
        first, last = int((b.start - base) // BIN_SEC), int((b.end - base - 1e-6) // BIN_SEC)
        for i in range(max(first, 0), min(last, 47) + 1):
            lo = base + i * BIN_SEC
            overlap = min(lo + BIN_SEC, b.end) - max(lo, b.start)
            if overlap > 0:
                per[i] += overlap * ratio
    return per


def golden_hours(valid: list[DayData]) -> dict | None:
    """找出「一半以上的有效天都在深度工作」的连续半小时段；有多段时取深度时长最多的一段。"""
    if not valid:
        return None
    total = [0.0] * 48
    hits = [0] * 48
    for d in valid:
        for i, sec in enumerate(deep_seconds_by_bin(d)):
            total[i] += sec
            hits[i] += sec >= GOLDEN_HIT_SEC
    rate = [h / len(valid) for h in hits]
    best, i = None, 0
    while i < 48:
        if rate[i] < GOLDEN_HIT_RATE:
            i += 1
            continue
        j = i
        while j + 1 < 48 and rate[j + 1] >= GOLDEN_HIT_RATE:
            j += 1
        score = sum(total[i:j + 1])
        if best is None or score > best[2]:
            best = (i, j, score)
        i = j + 1
    if best is None:
        return None
    i, j, score = best
    all_deep = sum(total)
    return {"start": _hhmm(i), "end": _hhmm(j + 1),
            "hit_rate": round(sum(rate[i:j + 1]) / (j - i + 1), 2),
            "share_of_deep": round(score / all_deep, 2) if all_deep else 0.0,
            "deep_min_per_day": round(score / len(valid) / 60)}


def golden_text(g: dict | None) -> str:
    if not g:
        return "还没有稳定的黄金时段：深度工作分散在不同时间，或者深度工作本身太少。"
    return (f"黄金专注时段是 {g['start']}–{g['end']}：{g['hit_rate']:.0%} 的工作日这段都在深度工作，"
            f"平均每天 {g['deep_min_per_day']} 分钟，占全部深度工作的 {g['share_of_deep']:.0%}。")


# ---------------------------------------------------------------------------
# 标签二：打扰源免疫力
# ---------------------------------------------------------------------------
def interrupters(valid: list[DayData]) -> list[dict]:
    """每个打扰源：平均每天打断几次；以及「从投入 ≥10 分钟的任务里被它拉走」后，
    15 分钟内回不到任何正事的比例 —— 闭环失败率（见 escaped）。"""
    """2026-12-03 起：打扰源不只是沟通软件，也包括视频/社交网站（distractions.target，
    比如 Edge 里的「哔哩哔哩」单独算，不会和在 Edge 里干的正事混在一起）；
    并且每个目标都算免疫力，不再只算前 3 名（分级提醒 L2 的豁免、L3 的「死穴」都要查它）。"""
    counts: Counter = Counter()
    exits: Counter = Counter()
    fails: Counter = Counter()
    for d in valid:
        r = d.report
        by_key = {t.key: t for t in r.tasks}
        blocks = d.blocks
        for i, b in enumerate(blocks):
            if b.state != "active" or distraction_target(b.process, b.title):
                continue
            # 打断次数：正事块里的短打断 + 正事块之后紧跟着去的分心目标（之后还有事，说明是中途被拉走）
            for s in b.interruptions:
                t = s.state == "active" and distraction_target(s.process, s.title)
                if t:
                    counts[t] += 1
            nxt = blocks[i + 1] if i + 1 < len(blocks) else None
            t = nxt is not None and nxt.state == "active" and distraction_target(nxt.process, nxt.title)
            if not t:
                continue
            if i + 2 < len(blocks):
                counts[t] += 1
            # 能不能抽身：从投入 ≥10 分钟的正事里被它拉走后，15 分钟内回没回到「任何」正事
            key = classify(b)[0]
            if by_key[key].active_sec < DEEP_FOCUS:
                continue
            verdict = escaped(blocks, i + 1)
            if verdict is None:
                continue                         # 聊完直接离开了电脑 / 当天数据到头了：不算样本
            exits[t] += 1
            fails[t] += not verdict
    result = []
    for src, n in counts.most_common():
        rate = fails[src] / exits[src] if exits[src] >= MIN_EXITS else None
        result.append({"app": src, "per_day": round(n / len(valid), 1), "exits": exits[src],
                       "fail_rate": None if rate is None else round(rate, 2),
                       "immunity": immunity(rate)})
    return result


def escaped(blocks: list, j: int, window: float = ESCAPE_WINDOW) -> bool | None:
    """blocks[j] 是被拉进去的分心目标。之后 window 秒内回到任何正事（非分心目标的专注块）→ True；
    一直泡在分心目标/零碎窗口里 → False；还没分出结果就离开了电脑或数据到头了 → None（不算样本）。
    2026-12-03 起替代「这件事当天还回没回来」：那种算法会把「做完了，顺手回个消息，接着做别的」也算成失败。"""
    t0 = blocks[j].start
    for x in blocks[j + 1:]:
        if x.start - t0 > window:
            return False
        if x.state != "active":
            return None
        if x.is_focus and not distraction_target(x.process, x.title):
            return True
    return None


def immunity(rate: float | None) -> str:
    if rate is None:
        return "样本不足"
    return "低" if rate >= 0.4 else "中" if rate >= 0.2 else "高"


def interrupters_text(items: list[dict]) -> str:
    if not items:
        return "很少被打断，没有明显的打扰源。"
    top = items[0]
    text = f"最大打扰源是{top['app']}，平均每天打断 {top['per_day']:g} 次"
    if top["fail_rate"] is not None:
        text += (f"；被它从投入的任务里拉走后，{top['fail_rate']:.0%} 的情况 15 分钟内没回到正事"
                 f"（免疫力{top['immunity']}）")
    text += "。"
    if len(items) > 1:
        text += "其次是" + "、".join(f"{x['app']}（每天 {x['per_day']:g} 次）" for x in items[1:3]) + "。"
    return text


# ---------------------------------------------------------------------------
# 标签三：项目关联图谱
# ---------------------------------------------------------------------------
def project_of(b: FocusBlock) -> str | None:
    """从编辑器标题里解析项目名；不是编辑器、或者解析不出来时返回 None。"""
    stem = b.process.rsplit(".", 1)[0].lower()
    title = b.title.strip()
    if stem in VSCODE_LIKE:
        parts = [p.strip() for p in title.split(" - ") if p.strip()]
        if len(parts) >= 3:
            return parts[-2]          # 文件 - 项目 - Visual Studio Code
        if len(parts) == 2:
            return parts[0]           # 项目 - Visual Studio Code（没打开具体文件）
    elif stem in JETBRAINS:
        parts = [p.strip() for p in title.replace(" – ", " - ").split(" - ") if p.strip()]
        if len(parts) >= 2:
            return parts[0]           # 项目 – 文件
    return None


def projects(valid: list[DayData], top: int = 3) -> list[dict]:
    minutes: Counter = Counter()
    days: defaultdict = defaultdict(set)
    companions: defaultdict = defaultdict(Counter)
    for d in valid:
        active = [b for b in d.blocks if b.state == "active"]
        projs = [project_of(b) for b in active]
        for i, (b, p) in enumerate(zip(active, projs)):
            if p:
                minutes[p] += b.active_sec
                days[p].add(d.day.date())
                continue
            if classify(b)[2]:
                continue               # 沟通软件算打扰源，不算项目的搭配软件
            # 夹在同一个项目的两段编辑之间（各自 30 分钟内）→ 是这个项目的搭配软件
            prev = next(((active[k], projs[k]) for k in range(i - 1, -1, -1) if projs[k]), None)
            nxt = next(((active[k], projs[k]) for k in range(i + 1, len(active)) if projs[k]), None)
            if prev and nxt and prev[1] == nxt[1] and b.start - prev[0].end <= COMPANION_GAP \
                    and nxt[0].start - b.end <= COMPANION_GAP:
                companions[prev[1]][app_name(b.process)] += b.active_sec
    result = []
    for p, sec in minutes.most_common(top):
        if sec < 30 * 60:
            break
        comp = [{"app": a, "minutes": round(s / 60)} for a, s in companions[p].most_common(3)
                if s >= 5 * 60]
        result.append({"name": p, "hours": round(sec / 3600, 1), "days": len(days[p]),
                       "companions": comp})
    return result


def projects_text(items: list[dict]) -> str:
    if not items:
        return "还没识别出主力项目（目前只认 VS Code / Cursor / JetBrains 系编辑器的标题）。"
    lines = []
    for p in items:
        head = f"{p['name']}（{p['hours']:g} 小时，{p['days']} 天）"
        if p["companions"]:
            lines.append(head + "：常穿插使用 " + "、".join(c["app"] for c in p["companions"]))
        else:
            lines.append(head + "：基本只在编辑器里完成")
    return "；".join(lines) + "。"


# ---------------------------------------------------------------------------
# 组装画像
# ---------------------------------------------------------------------------
def confidence(n_valid: int) -> str:
    return "低" if n_valid < 7 else "中" if n_valid < 14 else "高"


SUMMARY_SYSTEM = f"""你是一个说话极简、眼光很准的工作搭档。用户会给你他过去几周的工作习惯统计（只有时段、软件名、项目名和次数，没有屏幕内容）。
请用一句话总结他的工作画像，不超过 {SUMMARY_MAX_CHARS} 个字。

要求：
- 具体：抓住最值得注意的一两点（例如黄金时段在哪、被哪个软件拉走后最容易回不来）。
- 诚实：不客套、不鸡汤、不用表情符号、不说「加油」。
- 只根据给出的数据说话，不要编造。
- 参考语气：「上午 9 点半到 11 点半最能沉下心，最怕微信把你从代码里拉走。」

只输出一个 json 对象，不要任何其他文字，格式：{{"summary": "……"}}"""


def summary_payload(tags: dict, n_valid: int) -> dict:
    """发给大模型的只有聚合统计：时段、软件名、项目名、次数和比例。不含窗口标题、路径和具体日期。"""
    g = tags["golden_hours"]["evidence"]
    payload = {"有效工作日_天": n_valid}
    payload["黄金专注时段"] = None if not g else {
        "时段": f"{g['start']}-{g['end']}", "命中率": f"{g['hit_rate']:.0%}",
        "占深度工作比例": f"{g['share_of_deep']:.0%}"}
    payload["打扰源"] = [{"软件": x["app"], "每天打断_次": x["per_day"],
                       "被拉走后15分钟内没回到正事的比例": None if x["fail_rate"] is None else f"{x['fail_rate']:.0%}"}
                      for x in tags["interrupters"]["evidence"]]
    payload["主力项目"] = [{"项目": p["name"], "投入_小时": p["hours"],
                        "常搭配软件": [c["app"] for c in p["companions"]]}
                       for p in tags["projects"]["evidence"]]
    return payload


def offline_summary(tags: dict) -> str:
    parts = []
    g = tags["golden_hours"]["evidence"]
    if g:
        parts.append(f"{g['start']}–{g['end']} 最能沉下心")
    its = tags["interrupters"]["evidence"]
    if its:
        top = its[0]
        if top["immunity"] == "低":
            parts.append(f"最怕被{top['app']}拉走，拉走后常回不来")
        else:
            parts.append(f"最大打扰源是{top['app']}")
    return ("，".join(parts) + "。") if parts else "习惯还不明显，再多记录几天看看。"


def get_summary(tags: dict, n_valid: int, offline: bool, quiet: bool = False) -> tuple[str, str]:
    if not offline:
        try:
            data = chat_json(SUMMARY_SYSTEM, "工作习惯统计（JSON）：\n" +
                             json.dumps(summary_payload(tags, n_valid), ensure_ascii=False, indent=2),
                             max_tokens=200)
            text = data.get("summary")
            if isinstance(text, str) and text.strip():
                return enforce_length(text, SUMMARY_MAX_CHARS), data.get("_model", "")
            raise LLMUnavailable(f"模型输出字段不符合约定：{data}")
        except LLMUnavailable as exc:
            if not quiet:
                print(f"（大模型不可用：{exc} → 总结使用本地规则）", file=sys.stderr)
    return offline_summary(tags), "本地规则"


def compute_tags(valid: list[DayData]) -> dict:
    g = golden_hours(valid)
    its = interrupters(valid)
    ps = projects(valid)
    return {
        "golden_hours": {"text": golden_text(g), "locked": False, "evidence": g},
        "interrupters": {"text": interrupters_text(its), "locked": False, "evidence": its},
        "projects": {"text": projects_text(ps), "locked": False, "evidence": ps},
    }


def build_profile(days: list[DayData], window: tuple[datetime, datetime], offline: bool,
                  old: dict | None = None, now: float | None = None, quiet: bool = False) -> dict:
    """days = 窗口内的每一天；old = 上一版画像（用来保留用户 locked 的标签）。"""
    valid = [d for d in days if d.valid]
    profile = {
        "version": FORMAT_VERSION,
        "built_at": datetime.fromtimestamp(now or time.time()).isoformat(timespec="seconds"),
        "window": {"from": f"{window[0]:%Y-%m-%d}", "to": f"{window[1] - timedelta(days=1):%Y-%m-%d}",
                   "valid_days": len(valid), "confidence": confidence(len(valid))},
    }
    if len(valid) < MIN_DAYS:
        profile["status"] = "collecting"
        profile["summary"] = {"text": f"数据采集中：已有 {len(valid)} 个有效工作日（当天专注 ≥1 小时），"
                                      f"满 {MIN_DAYS} 天后生成画像。", "source": "本地规则", "locked": False}
        profile["tags"] = {}
    else:
        profile["status"] = "ready"
        tags = compute_tags(valid)
        text, source = get_summary(tags, len(valid), offline, quiet)
        profile["summary"] = {"text": text, "source": source, "locked": False}
        profile["tags"] = tags
    # 用户锁定过的内容原样保留
    if old:
        if isinstance(old.get("summary"), dict) and old["summary"].get("locked"):
            profile["summary"] = old["summary"]
        for key, tag in (old.get("tags") or {}).items():
            if isinstance(tag, dict) and tag.get("locked"):
                profile["tags"][key] = tag
    return profile


# ---------------------------------------------------------------------------
# 读写 profile.json
# ---------------------------------------------------------------------------
def read_profile(path: Path = PROFILE_PATH) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_profile(profile: dict, path: Path = PROFILE_PATH) -> None:
    """先写临时文件再替换，写到一半断电也不会留下坏文件。"""
    path = Path(path)
    tmp = path.with_name(path.stem + ".tmp.json")       # 同样被 .gitignore 的 profile*.json 覆盖
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def needs_rebuild(path: Path = PROFILE_PATH, now: float | None = None) -> bool:
    profile = read_profile(path)
    if not profile:
        return True
    try:
        built = datetime.fromisoformat(profile["built_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return True
    days = REBUILD_READY_DAYS if profile.get("status") == "ready" else REBUILD_COLLECTING_DAYS
    return (now or time.time()) - built >= days * 86400


def spawn_background_build(path: Path = PROFILE_PATH, now: float | None = None):
    """供 tracker 调用：画像过期了就起一个无窗口、最低优先级的子进程去重建，自己立刻返回。
    子进程断网、超时、崩溃都与 tracker 无关。返回 Popen 对象（没必要重建时返回 None）。"""
    if not needs_rebuild(path, now):
        return None
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS
    return subprocess.Popen([sys.executable, str(ROOT / "habits.py"), "build", "--quiet"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, cwd=str(ROOT), creationflags=flags)


# ---------------------------------------------------------------------------
# 给日报用的「平时」基线
# ---------------------------------------------------------------------------
def baseline_from(days: list[DayData]) -> dict | None:
    valid = [d for d in days if d.valid]
    if len(valid) < MIN_DAYS:
        return None
    return {"days": len(valid),
            "frag_index": round(statistics.median(d.report.frag_index for d in valid), 1),
            "focus_sec": statistics.median(d.report.focus_sec for d in valid)}


def baseline_for(day: datetime, demo: bool = False) -> dict | None:
    """day 之前 14 天里有效工作日的中位数（不含 day 当天）。中位数不怕个别极端的日子。"""
    first = day - timedelta(days=BASELINE_DAYS)
    days = demo_history(day, BASELINE_DAYS) if demo else load_days(first, BASELINE_DAYS)
    return baseline_from(days)


# ---------------------------------------------------------------------------
# 演示数据：虚构的多日历史
# ---------------------------------------------------------------------------
DEMO_WX = ("Weixin.exe", "项目群")
DEMO_DAYS = 21


def demo_workday(day: datetime, rng: random.Random) -> list[Segment]:
    """虚构的一个工作日，规律是固定的、细节每天随机：
    09:00 零碎热身 → 09:30–11:30 在 atlas-app 里深度编码（穿插查文档）→ 午饭 →
    下午在 billing-api 上被微信反复拉走，一半的时候顺着滑进微博，十几分钟回不到正事上。
    约五分之一的日子上午 10 点有个会，打乱了黄金时段。"""
    segs: list[Segment] = []
    t = day.replace(hour=9, minute=rng.randint(0, 3)).timestamp()

    def add(minutes: float, proc: str, title: str, state: str = "active") -> None:
        nonlocal t
        segs.append(Segment(t, t + minutes * 60, state, "[空闲]" if state == "idle" else proc, title))
        t += minutes * 60

    def code(file: str, project: str, minutes: float) -> None:
        add(minutes, "Code.exe", f"{file} - {project} - Visual Studio Code")

    # 09:00–09:30 热身：邮件、群聊、资讯，都很零碎
    for proc, title, m in [("OUTLOOK.EXE", "收件箱 - Outlook", 6), (*DEMO_WX, 7),
                           ("msedge.exe", "行业资讯 - Microsoft Edge", 5), (*DEMO_WX, 5),
                           ("OUTLOOK.EXE", "收件箱 - Outlook", 5)]:
        add(m, proc, title)
    t = day.replace(hour=9, minute=30).timestamp() + rng.randint(0, 4) * 60

    # 09:30–11:30 上午深度编码
    a, b = rng.sample(["parser.py", "router.py", "schema.py", "cli.py"], 2)
    has_meeting = rng.random() < 0.2
    code(a, "atlas-app", 28 + rng.randint(-2, 2))
    add(4, "chrome.exe", "Python 3.12 文档 - Google Chrome")
    if has_meeting:
        add(60, "wemeetapp.exe", "需求评审 - 腾讯会议")
    else:
        part = 15 + rng.randint(-1, 1)
        code(a, "atlas-app", part)
        add(0.6, *DEMO_WX)                                        # 块内的一次短打断
        code(a, "atlas-app", part)
        add(3, "chrome.exe", "Python 3.12 文档 - Google Chrome")
    code(b, "atlas-app", 26 + rng.randint(-2, 2))
    add(4, "msedge.exe", "Stack Overflow - Microsoft Edge")
    code(b, "atlas-app", 25 + rng.randint(-2, 2))
    add(12, *DEMO_WX)                                             # 上午收尾被拉进群聊

    # 午饭
    t = max(t, day.replace(hour=12).timestamp())
    add(85 + rng.randint(0, 10), "idle", "", state="idle")

    # 下午：billing-api 上的几件小事，被微信反复拉走
    files = rng.sample(["invoice.py", "refund.py", "tax.py", "report.py", "export.py"], 4)
    order = [0, 1, 0, 2, 1, 2, 3, 3]
    for k, idx in enumerate(order):
        code(files[idx], "billing-api", 7 + rng.randint(0, 2))
        add(4 + rng.randint(0, 2), "Weixin.exe", rng.choice(["项目群", "李四", "王五"]))
        if k % 2 == 1:                                            # 一半的时候从微信滑进微博，15 分钟都没抽身
            add(12 + rng.randint(0, 3), "msedge.exe", "热搜 - 微博 - Microsoft Edge")
        if k == 3:
            add(3, "msedge.exe", "SQL 窗口函数 - Microsoft Edge")
    add(15, "EXCEL.EXE", "排期表.xlsx - Excel")
    add(30, "idle", "", state="idle")
    return segs


def demo_history(before_day: datetime, n_days: int, seed: int = 7) -> list[DayData]:
    """before_day 之前 n_days 天的虚构历史（周末不上班，没有数据）。"""
    rng = random.Random(seed)
    days = []
    for i in range(n_days, 0, -1):
        day = midnight(before_day) - timedelta(days=i)
        if day.weekday() < 5:
            days.append(make_day(day, demo_workday(day, rng)))
    return days


# ---------------------------------------------------------------------------
# show：渲染成 Markdown
# ---------------------------------------------------------------------------
def render_profile(p: dict | None) -> str:
    if not p:
        return "还没有画像。先运行：python habits.py build"
    w = p.get("window", {})
    lines = ["# 长期偏好画像", "",
             f"> {w.get('from')} ~ {w.get('to')} · 有效工作日 {w.get('valid_days')} 天 · "
             f"置信度 {w.get('confidence')} · 生成于 {p.get('built_at', '').replace('T', ' ')}", ""]
    s = p.get("summary") or {}
    lock = " 🔒" if s.get("locked") else ""
    lines += [f"**{s.get('text', '')}**", f"—— {s.get('source', '')}{lock}", ""]
    for key, name in TAG_NAMES.items():
        tag = (p.get("tags") or {}).get(key)
        if not tag:
            continue
        lock = "（🔒 已锁定，重建时保留）" if tag.get("locked") else ""
        lines += [f"## {name}{lock}", "", f"- {tag.get('text', '')}"]
        if key == "interrupters" and not tag.get("locked"):
            for x in tag.get("evidence") or []:
                rate = "—" if x["fail_rate"] is None else f"{x['fail_rate']:.0%}"
                lines.append(f"  - {x['app']}：每天 {x['per_day']:g} 次 · 被拉走 {x['exits']} 次 · "
                             f"15分钟内没回到正事 {rate} · 免疫力 {x['immunity']}")
        lines.append("")
    lines.append("> 想修正某个标签：编辑 profile.json，改写它的 \"text\" 并把 \"locked\" 设为 true。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    load_env()

    parser = argparse.ArgumentParser(description="长期偏好画像")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_build = sub.add_parser("build", help="萃取画像并写入 profile.json")
    p_build.add_argument("--demo", action="store_true", help="用 3 周虚构数据演示")
    p_build.add_argument("--offline", action="store_true", help="总结不调大模型")
    p_build.add_argument("--dry-run", action="store_true", help="只打印发给大模型的内容，不联网、不写文件")
    p_build.add_argument("--quiet", action="store_true", help="什么都不打印（tracker 后台调用时用）")
    p_show = sub.add_parser("show", help="打印画像")
    p_show.add_argument("--demo", action="store_true", help="看演示画像")
    args = parser.parse_args()

    path = DEMO_PROFILE_PATH if args.demo else PROFILE_PATH
    if args.cmd == "show":
        print(render_profile(read_profile(path)))
        return

    today = midnight(datetime.now())
    n_days = DEMO_DAYS if args.demo else WINDOW_DAYS
    first = today - timedelta(days=n_days)
    days = demo_history(today, n_days) if args.demo else load_days(first, n_days)
    valid = [d for d in days if d.valid]
    if args.dry_run:
        if len(valid) < MIN_DAYS:
            print(f"有效工作日只有 {len(valid)} 天（不足 {MIN_DAYS} 天），不会调用大模型。")
        else:
            print("===== 将要发给大模型的内容（system 提示词省略）=====")
            print(json.dumps(summary_payload(compute_tags(valid), len(valid)),
                             ensure_ascii=False, indent=2))
        return
    profile = build_profile(days, (first, today), args.offline, read_profile(path), quiet=args.quiet)
    write_profile(profile, path)
    if not args.quiet:
        print(render_profile(profile))
        print(f"\n（已写入 {path.name}）")


if __name__ == "__main__":
    main()
