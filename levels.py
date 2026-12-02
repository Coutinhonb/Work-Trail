"""
L0–L4 分级提醒：同一套规则，装在不同人的电脑上，靠长期画像（profile.json）长出不同的性格。

    L0 静默底座   默认状态；冷却期、L4 静音期内也是它。只记录，不出声。
    L1 归来唤醒   离开电脑够久再回来 → 帮你「读档」。（tracker 的回归检测 + assistant.auto_remind）
    L2 常规防漂   人没走，但从一件 ≥10 分钟的正事里滑出去 15 分钟没回来，一半以上时间泡在分心目标里，
                  而且此刻还待在分心目标里（已经自己回到正事的，不再马后炮）→ 温和拉回一次。
                  画像证明对某个软件「免疫力高」（比如用微信干活、聊完马上回来），自动豁免，
                  并且算作正事的延续：漂移从离开它那一刻才开始计时。
    L3 心流护卫   画像实锤的「死穴」（免疫力低）+ 高价值时刻（个人黄金时段，或刚累计专注 ≥30 分钟）
                  → 进去满 5 分钟就提醒（短引信）。冷启动期没有画像，L3 自然不会触发。
    L4 认知熔断   ① 40 分钟内从分心目标回到正事 ≥3 次（每次打断 ≥1 分钟、前后两端都是正事，
                    回到的可以是同项目的另一个文件），且这 40 分钟里正事累计满 10 分钟
                    → 刚回来时发一条「别硬撑」，然后静音 60 分钟；
                    冷启动期（还没有画像）沟通软件不计入：分不清它是不是这个人的生产工具，
                    不能误伤高频回消息的人；画像出来后，免疫力不是「高」的沟通软件才计入；
                  ② L2/L3 提醒过了，又过 15 分钟还没回去 → **不再发通知**，无声退下：静音 60 分钟，这个断点不再催。

每个断点最多提醒一次（L2、L3 谁先满足谁说）；所有级别共用 tracker.Notifier 的 15 分钟冷却。
用 .env 里的 WORKTRAIL_LEVELS=1,2,3,4 开关各级（默认全开；写 0 就只记录不提醒）。

「只看不动手」（放手看视频、读文档，没锁屏、不到 30 分钟、前后是同一件事）不算离开，那段时间算回那个窗口
（insights.absorb_passive，和 L1 的口径一致）；放手期间不出声，人一动鼠标就补算。

功耗：判定全部在 tracker 进程的内存里做（最近 3 小时的片段，不查数据库），只在切换窗口时、
以及每 60 秒检查一次，每次几毫秒；只有真要出声时才起一个低优先级子进程（assistant.py nudge）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable

import journal
from assistant import (PROFILE_PATH, app_label, append_log, exempt_targets, find_return_breakpoint,
                       load_profile, main_title, window_info)
from distractions import COMM_APPS, target
from insights import DEEP_FOCUS, FocusBlock, Segment, absorb_passive, build_focus_blocks
from llm import load_env

LEVELS_ENV = "WORKTRAIL_LEVELS"
ALL_LEVELS = frozenset({1, 2, 3, 4})

GUARD_INTERVAL = 60.0        # tracker 每隔多少秒调用一次 check（切换窗口时也会调用）
BUFFER = 3 * 3600            # 内存里只留最近 3 小时的片段
PROFILE_REFRESH = 3600.0     # 每小时重新读一次 profile.json

DRIFT_FUSE = 15 * 60         # L2：滑出正事 15 分钟（长引信）
DRIFT_SHARE = 0.5            # L2：这段时间里一半以上泡在分心目标里
L3_FUSE = 5 * 60             # L3：进入死穴满 5 分钟（短引信）
L3_FLOW = 30 * 60            # L3：刚累计专注 ≥30 分钟，算高价值时刻（作息不规律、没有黄金时段的人也能被护住）
L3_GOLDEN_MIN_LEFT = 10      # L3：黄金时段只剩不到 10 分钟就不算了
L4_WINDOW = 40 * 60          # L4①：看最近 40 分钟
L4_TRIPS = 3                 # L4①：同一件正事被打断 ≥3 次
L4_TRIP_MIN = 60.0           # L4①：每次打断 ≥1 分钟才算（瞄一眼马上回来的不算，否则会骚扰最自律的人）；
                             #       正事也要连续 ≥1 分钟才算「回来了」（路过的窗口不算）
COMM_NAMES = frozenset(COMM_APPS.values())   # 沟通软件的显示名（微信、飞书、Slack……）
L4_FRESH = 3 * 60            # L4①：只在刚回到正事的 3 分钟内判定，回去又专注起来了就别再打扰
L4_GIVEUP = 15 * 60          # L4②：提醒后又过 15 分钟还没回去
MUTE = 60 * 60               # L4：静音 60 分钟
KEEP_STATE = 24 * 3600       # 提醒记录只留一天


def enabled_levels(raw: str | None = None) -> frozenset[int]:
    """读 WORKTRAIL_LEVELS（环境变量或 .env）。没写 → 全开；写 0 → 只记录不提醒；写错 → 全开。"""
    if raw is None:
        load_env()
        raw = os.environ.get(LEVELS_ENV)
    if raw is None or not raw.strip():
        return ALL_LEVELS
    try:
        picked = {int(x) for x in raw.replace("，", ",").split(",") if x.strip()}
    except ValueError:
        return ALL_LEVELS
    return frozenset(picked & ALL_LEVELS)


def describe_levels(levels: frozenset[int]) -> str:
    return "、".join(f"L{n}" for n in sorted(levels)) or "无（L0：只记录，不提醒）"


def _mins(sec: float) -> int:
    return max(1, round(sec / 60))


class Guardian:
    """L2–L4 的判定器。tracker 每关闭一个片段调用 closed()，每次切换窗口、以及每 60 秒调用 check()。
    check() 返回本次做了什么（"L2" / "L3" / "L4a" / "L4b"，或 None），方便测试；出任何错都不影响 tracker。"""

    def __init__(self, levels: frozenset[int], notifier,
                 spawn_nudge: Callable[[dict], object] | None = None,
                 profile_fn: Callable[[float], dict | None] | None = None,
                 log_fn: Callable[[str], None] | None = None,
                 event_fn: Callable[[dict], object] | None = None):
        self.levels = levels
        self.notifier = notifier
        self.spawn_nudge = spawn_nudge or spawn_nudge_process
        self.profile_fn = profile_fn or (lambda now: load_profile(PROFILE_PATH, now))
        self.log_fn = log_fn or append_log
        # 提醒档案（工作台用）。测试传了自己的 log_fn 却没传 event_fn 时不写档案，免得污染真实文件
        self.event_fn = event_fn or (journal.record if log_fn is None else (lambda e: None))
        self.segs: list[Segment] = []
        self.fired: dict[tuple, float] = {}       # 断点 → L2/L3 提醒的时刻
        self.archived: set[tuple] = set()          # L4② 归档的断点：不再催
        self.fused_at = float("-inf")              # L4① 上一次熔断的时刻
        self._profile: dict | None = None
        self._profile_at = float("-inf")

    # -- 输入 -----------------------------------------------------------------
    def closed(self, start: float, end: float, state: str, process: str, title: str) -> None:
        if end <= start:
            return
        self.segs.append(Segment(start, end, state, process, title))
        cutoff = end - BUFFER
        while self.segs and self.segs[0].end < cutoff:
            self.segs.pop(0)

    # -- 画像 -----------------------------------------------------------------
    def profile(self, now: float) -> dict | None:
        if now - self._profile_at >= PROFILE_REFRESH:
            self._profile_at = now
            self._profile = self.profile_fn(now)
        return self._profile

    @staticmethod
    def immunity_map(profile: dict | None) -> dict[str, dict]:
        try:
            items = profile["tags"]["interrupters"]["evidence"]
            return {x["app"]: x for x in items if isinstance(x, dict) and "app" in x}
        except Exception:  # noqa: BLE001  画像缺了、被手改坏了：当作没有
            return {}

    @staticmethod
    def golden_left(profile: dict | None, now: float) -> tuple[str, int] | None:
        """现在是不是在个人黄金时段里：返回（「09:30-11:30」，还剩几分钟）。"""
        try:
            g = profile["tags"]["golden_hours"]["evidence"]
            start = int(g["start"][:2]) * 60 + int(g["start"][3:5])
            end = int(g["end"][:2]) * 60 + int(g["end"][3:5])
            t = datetime.fromtimestamp(now)
            cur = t.hour * 60 + t.minute
            if start <= cur < end and end - cur >= L3_GOLDEN_MIN_LEFT:
                return f"{g['start']}-{g['end']}", end - cur
        except Exception:  # noqa: BLE001
            pass
        return None

    # -- 判定 -----------------------------------------------------------------
    def check(self, now: float, current: tuple | None) -> str | None:
        """current = 当前窗口（开始时刻, now, 状态, 进程, 核心标题）。"""
        if current is None or current[2] != "active" or not (self.levels & {2, 3, 4}):
            return None
        self._prune(now)
        cur = Segment(*current)
        recent = self._since_last_away(absorb_passive(self.segs + [cur]))
        profile = self.profile(now)
        imm = self.immunity_map(profile)
        exempt = exempt_targets(profile)

        def drifting(s: Segment) -> bool:
            t = s.state == "active" and target(s.process, s.title)
            return bool(t) and imm.get(t, {}).get("immunity") != "高"   # 免疫力高 = 生产工具，豁免

        cur_target = target(cur.process, cur.title)
        if 4 in self.levels and not cur_target:
            if profile is None:
                def trip(s: Segment) -> bool:
                    return drifting(s) and target(s.process, s.title) not in COMM_NAMES
            else:
                trip = drifting
            act = self._fragmentation(recent, now, trip)
            if act:
                return act

        blocks = build_focus_blocks(recent)
        blocks.append(FocusBlock("idle", "[现在]", "", now, now, 0.0))   # 让当前窗口也参与「找断点」
        found = find_return_breakpoint(blocks, exempt)
        if found is None:
            return None
        anchor = found[0]
        if anchor.key == cur.key:
            return None                                   # 就在这件正事上，没有漂移
        episode = (anchor.key, round(anchor.end))
        if episode in self.archived:
            return None

        after = [Segment(max(s.start, anchor.end), s.end, s.state, s.process, s.title)
                 for s in recent if s.end > anchor.end]
        total = sum(s.duration for s in after)
        lost = Counter()
        for s in after:
            if drifting(s):
                lost[target(s.process, s.title)] += s.duration
        share = sum(lost.values()) / total if total else 0.0
        base = {"task": anchor.title, "process": anchor.process, "task_min": _mins(anchor.active_sec),
                "drift_min": _mins(now - anchor.end), "task_end": anchor.end,
                "where": [[name, _mins(sec)] for name, sec in lost.most_common(2)],
                "related": [window_info(b) for b in found[2]],
                "path": self._path(anchor, after)}

        if episode in self.fired:
            # L4②：提醒过了、此刻还泡在分心目标里 → 不再发通知，无声退下
            if (4 in self.levels and drifting(cur) and share >= DRIFT_SHARE
                    and now - self.fired[episode] >= L4_GIVEUP):
                self.notifier.mute(MUTE)
                self.archived.add(episode)
                self.log_fn(f"{datetime.fromtimestamp(now):%Y-%m-%d %H:%M} | L4 熔断（无声） | "
                            f"提醒过「{anchor.title}」后又过了 {_mins(now - self.fired[episode])} 分钟仍未回去："
                            f"静音 60 分钟，这个断点不再催")
                self._event({"kind": "silent", "level": 4, "at": now, "title": "L4 无声退下",
                             "message": "没有发通知：静音 60 分钟，这个断点不再催",
                             "why": f"提醒过「{main_title(anchor.title)}」之后，又过了 "
                                    f"{_mins(now - self.fired[episode])} 分钟你仍在分心目标里。"
                                    "再催只会更烦，所以安静退下，等你自己回来。",
                             "path": base["path"], "breakpoint": self._bp(anchor), "related": base["related"],
                             "targets": [n for n, _ in base["where"]]})
                return "L4b"
            return None

        # L3：进了自己的死穴，且此刻很值钱
        info = imm.get(cur_target or "", {})
        if 3 in self.levels and cur_target and info.get("immunity") == "低":
            stay = 0.0
            for s in reversed(recent):
                if s.state != "active" or target(s.process, s.title) != cur_target:
                    break
                stay += s.duration
            golden = self.golden_left(profile, now)
            if stay >= L3_FUSE and (golden or anchor.active_sec >= L3_FLOW):
                payload = {**base, "level": 3, "target": cur_target, "stay_min": _mins(stay),
                           "fail_rate": info.get("fail_rate"),
                           "golden": golden[0] if golden else None,
                           "golden_left_min": golden[1] if golden else None}
                return self._fire(3, episode, now, payload)

        # L2：温水煮青蛙。此刻必须还在分心目标里：被冷却挡住的那次，等冷却结束时人已经自己回到正事了，
        # 或者已经开始做一件新的正事（还没满 10 分钟、成不了新断点），都不能再催回旧事
        if 2 in self.levels and drifting(cur) and share >= DRIFT_SHARE and now - anchor.end >= DRIFT_FUSE:
            return self._fire(2, episode, now, {**base, "level": 2})
        return None

    def _event(self, event: dict) -> None:
        try:
            self.event_fn(event)
        except Exception:  # noqa: BLE001  档案写不进去不影响提醒
            pass

    @staticmethod
    def _bp(anchor: FocusBlock) -> dict:
        return {**window_info(anchor), "end": anchor.end}

    @staticmethod
    def _path(anchor: FocusBlock, after: list[Segment]) -> str:
        """「14:15 离开「a.py」→ 哔哩哔哩 16 分钟 → Edge 2 分钟」：同一个去处连着的合并，最多 4 段。"""
        steps: list[list] = []
        for s in after:
            name = target(s.process, s.title) or app_label(s.process)
            if steps and steps[-1][0] == name:
                steps[-1][1] += s.duration
            else:
                steps.append([name, s.duration])
        head = f"{datetime.fromtimestamp(anchor.end):%H:%M} 离开「{main_title(anchor.title)}」"
        return " → ".join([head] + [f"{n} {_mins(sec)} 分钟" for n, sec in steps[:4] if sec >= 30])

    def _fire(self, level: int, episode: tuple, now: float, payload: dict) -> str | None:
        info = {"level": level, "breakpoint": {"process": payload["process"], "app": app_label(payload["process"]),
                                               "title": payload["task"], "minutes": payload["task_min"],
                                               "end": payload["task_end"]},
                "path": payload["path"], "targets": [n for n, _ in payload["where"]]}
        if not self.notifier.spawn(lambda: self.spawn_nudge(payload), info):
            return None                                    # 冷却/静音/上一个还没说完：下一分钟再看
        self.fired[episode] = now
        return f"L{level}"

    def _fragmentation(self, recent: list[Segment], now: float,
                       drifting: Callable[[Segment], bool]) -> str | None:
        """L4①：刚回到正事。看最近 40 分钟里，从分心目标回到正事（任意正事，同项目换个文件也算）几次。
        把片段折成「正事段 / 打断段」交替：正事段 = 连续的非分心窗口，且 ≥1 分钟（路过的窗口并进打断段）；
        一次打断要算数：前后两端都是正事段、回来的那一刻在 40 分钟内、里面泡在未豁免分心目标里 ≥1 分钟且占一半以上
        （「查 2 分钟文档 → 回 1.5 分钟微信 → 回代码」：文档本身就是正事段，那 1.5 分钟微信单独算一次打断）。"""
        if now - self.fused_at < MUTE:
            return None
        runs: list[list] = []          # [是正事, 起, 止, 分心秒数, 去了哪些目标]
        for s in recent:
            work = s.state == "active" and not target(s.process, s.title)
            d = s.duration if drifting(s) else 0.0
            if runs and runs[-1][0] == work:
                runs[-1][2] = s.end
                runs[-1][3] += d
            else:
                runs.append([work, s.start, s.end, d, set()])
            if d:
                runs[-1][4].add(target(s.process, s.title))
        folded: list[list] = []
        for r in runs:
            if r[0] and r[2] - r[1] < L4_TRIP_MIN:
                r = [False, r[1], r[2], 0.0, set()]     # 不满 1 分钟的正事段：只是路过
            if folded and folded[-1][0] == r[0]:
                folded[-1][2] = r[2]
                folded[-1][3] += r[3]
                folded[-1][4] |= r[4]
            else:
                folded.append(r)
        if not folded or not folded[-1][0] or now - folded[-1][1] > L4_FRESH:
            return None                                # 不是「刚回到正事」
        lo = now - L4_WINDOW
        work_sec = sum(max(0.0, r[2] - max(r[1], lo)) for r in folded if r[0])
        if work_sec < DEEP_FOCUS:
            return None
        trips, lost, last_counted = 0, Counter(), False
        for k in range(1, len(folded) - 1):
            gap = folded[k]
            if gap[0]:
                continue
            counted = (folded[k + 1][1] >= lo and gap[3] >= L4_TRIP_MIN
                       and gap[3] >= 0.5 * (gap[2] - gap[1]))
            if counted:
                trips += 1
                lost.update(gap[4])
            last_counted = counted                     # 循环结束时 = 紧挨着「现在」的那次打断
        if trips < L4_TRIPS or not last_counted:
            return None
        self.fused_at = now
        cur = recent[-1]
        payload = {"level": 4, "task": cur.title, "process": cur.process, "trips": trips,
                   "where": [[name, n] for name, n in lost.most_common(2)]}
        spoke = self.notifier.spawn(lambda: self.spawn_nudge(payload),
                                    {"level": 4, "targets": [n for n, _ in payload["where"]]})
        self.notifier.mute(MUTE)
        if not spoke:
            self.log_fn(f"{datetime.fromtimestamp(now):%Y-%m-%d %H:%M} | L4 熔断（冷却中，未发通知） | "
                        f"「{cur.title}」40 分钟内被打断 {trips} 次：静音 60 分钟")
            self._event({"kind": "silent", "level": 4, "at": now, "title": "L4 专注熔断（未发通知）",
                         "message": "刚提醒过别的事，这次没发通知，但同样静音 60 分钟",
                         "why": f"过去 40 分钟里，你从{'、'.join(n for n, _ in payload['where']) or '分心目标'}"
                                f"回到正事 {trips} 次，每次都超过 1 分钟。",
                         "breakpoint": {"process": cur.process, "app": app_label(cur.process),
                                        "title": cur.title, "minutes": None, "end": now},
                         "targets": [n for n, _ in payload["where"]]})
        return "L4a"

    def _prune(self, now: float) -> None:
        """「提醒过 / 归档 / 熔断过」的记录只留一天：断点 90 分钟就过期了，留着只会让长期不关机的进程越来越占内存。"""
        old = now - KEEP_STATE
        self.fired = {k: t for k, t in self.fired.items() if t >= old}
        self.archived = {ep for ep in self.archived if ep[1] >= old}

    @staticmethod
    def _since_last_away(segs: list[Segment]) -> list[Segment]:
        """只看最近一次离开电脑之后的片段：离开再回来是 L1 的事，L2–L4 只管「人在电脑前」。
        传进来的片段已经过 absorb_passive：只看不动手的空闲已经算回窗口，不再被当成离开。"""
        for i in range(len(segs) - 1, -1, -1):
            if segs[i].state != "active":
                return segs[i + 1:]
        return list(segs)


def spawn_nudge_process(payload: dict):
    """起一个低优先级子进程跑「assistant.py nudge」，自己立刻返回。内容经环境变量传入（不出现在命令行里）。"""
    has_console = sys.stdout is not None and getattr(sys.stdout, "isatty", lambda: False)()
    flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS
    if not has_console:
        flags |= subprocess.CREATE_NO_WINDOW
    out = None if has_console else subprocess.DEVNULL
    env = {**os.environ, "WT_NUDGE": json.dumps(payload, ensure_ascii=False)}
    here = Path(__file__).resolve().parent
    return subprocess.Popen([sys.executable, str(here / "assistant.py"), "nudge"],
                            stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env,
                            cwd=str(here), creationflags=flags)


def make_guardian(levels: frozenset[int], notifier) -> Guardian | None:
    return Guardian(levels, notifier) if levels & {2, 3, 4} else None
