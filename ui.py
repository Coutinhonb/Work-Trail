"""
Work Trail 工作台（第一版）：只有你自己打开时才出现的本地网页。

    python tracker.py ui           打开工作台（记录器在跑就直接打开；没跑就临时起一个只读的）
    python tracker.py ui --demo    用虚构数据看完整效果（读档台、防社死拦截、L4 无声退下……）
    python ui.py serve --demo      同上，调试用（不检查记录器）

形态：
- 平时作为记录器（tracker.py run）的守护线程运行，只监听 127.0.0.1。没人访问时阻塞在等待连接上，CPU 为 0。
- 记录器没在跑时，`tracker.py ui` 临时起一个前台服务，10 分钟没人访问自动退出。
- 页面是一个内嵌的 HTML（原生 HTML/CSS/JS，不引用任何外部资源），数据走 /api/state。

安全（本机网页也会被你浏览器里打开的其他网站「够到」，所以必须设防）：
- 只绑定 127.0.0.1；检查 Host 头（防 DNS 重绑定）；
- 页面和所有接口都要令牌（ui.token，第一次运行生成，之后不变，所以书签和开始菜单快捷方式一直有效）；
- 会改东西的接口只收 POST + JSON + 自定义请求头里的令牌，并检查 Origin（别的网站发不出这种请求）；
- 响应禁止缓存、禁止被嵌入，页面不加载任何外部资源。

零打扰：工作台从不主动弹出。只有用户点通知、点快捷方式、敲命令时才打开浏览器；
「回到断点」也只在用户点按钮后才把那个窗口切到前台。
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import journal

DEFAULT_PORT = 47321
PORT_TRIES = 10                 # 默认端口被占用时，往后再试几个，都不行就让系统随便给一个
STANDALONE_IDLE = 600           # 临时工作台：10 分钟没人访问就自动退出
MAX_BODY = 16_384
HERE = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# 令牌与地址
# ---------------------------------------------------------------------------
def load_token(path: Path = journal.TOKEN_PATH) -> str:
    """读本机令牌；没有就生成一个存起来（已被 .gitignore 忽略）。"""
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
        if len(token) >= 20:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    Path(path).write_text(token, encoding="utf-8")
    return token


def page_url(port: int, token: str, demo: bool = False, fragment: str = "") -> str:
    return f"http://127.0.0.1:{port}/?t={token}" + ("&demo=1" if demo else "") + (f"#{fragment}" if fragment else "")


# ---------------------------------------------------------------------------
# 「回到断点」：用户点了按钮，才把那个窗口切到前台
# ---------------------------------------------------------------------------
_user32 = ctypes.WinDLL("user32", use_last_error=True) if os.name == "nt" else None
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
if _user32 is not None:
    _ENUM = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    _user32.EnumWindows.argtypes = [_ENUM, wt.LPARAM]
    for _name in ("IsWindowVisible", "IsIconic", "SetForegroundWindow", "BringWindowToTop"):
        getattr(_user32, _name).argtypes = [wt.HWND]
    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
    _user32.GetWindow.restype = wt.HWND
    _user32.GetForegroundWindow.restype = wt.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    _user32.FlashWindow.argtypes = [wt.HWND, wt.BOOL]


def list_windows() -> list[tuple[int, str, str]]:
    """可见的顶层窗口：(句柄, 进程名, 核心标题)。拿不到信息的窗口跳过，绝不抛异常。"""
    if _user32 is None:
        return []
    from title_rules import clean_title
    from tracker import get_exe_path, get_pid, get_window_title, resolve_uwp_pid
    found: list[tuple[int, str, str]] = []

    def cb(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd) or _user32.GetWindow(hwnd, 4):   # 4 = GW_OWNER：跳过附属小窗
                return True
            title = get_window_title(hwnd)
            if not title:
                return True
            pid = get_pid(hwnd)
            exe = get_exe_path(pid)
            if exe.lower().endswith("applicationframehost.exe"):
                exe = get_exe_path(resolve_uwp_pid(hwnd, pid)) or exe
            if exe:
                found.append((hwnd, Path(exe).name, clean_title(title)))
        except Exception:  # noqa: BLE001
            pass
        return True
    try:
        _user32.EnumWindows(_ENUM(cb), 0)
    except Exception:  # noqa: BLE001
        pass
    return found


def match_window(windows: list[tuple[int, str, str]], process: str, title: str) -> tuple[str, int | None]:
    """在窗口列表里找断点：("exact" / "similar", 句柄)；只有同一个软件开着 → ("app", None)；都没有 → ("none", None)。"""
    from assistant import main_title
    same_app = [w for w in windows if w[1].lower() == (process or "").lower()]
    for hwnd, _p, t in same_app:
        if t == title:
            return "exact", hwnd
    head = main_title(title or "")
    for hwnd, _p, t in same_app:
        if head and main_title(t) == head:
            return "similar", hwnd
    return ("app", None) if same_app else ("none", None)


def bring_to_front(hwnd: int) -> bool:
    """把窗口切到前台。Windows 不让后台进程随便抢前台，所以借用当前前台窗口（浏览器）的输入队列；
    还是不行就让它在任务栏闪烁，由用户点一下。"""
    if _user32 is None:
        return False
    try:
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, 9)                       # 9 = SW_RESTORE：最小化了就还原
        fg = _user32.GetForegroundWindow()
        me = _kernel32.GetCurrentThreadId()
        other = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(other and other != me and _user32.AttachThreadInput(me, other, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(me, other, False)
        if _user32.GetForegroundWindow() == hwnd:
            return True
        _user32.FlashWindow(hwnd, True)
    except Exception:  # noqa: BLE001
        pass
    return False


def focus_breakpoint(process: str, title: str, app: str = "", windows=None, front=bring_to_front) -> dict:
    """「回到断点」按钮：返回 {ok, message}，页面原样显示。"""
    from assistant import app_label, main_title
    from title_rules import REDACTED
    app = app or app_label(process or "")
    head = main_title(title or "") or app
    if title == REDACTED:
        return {"ok": False, "message": f"这是隐私窗口，记录里没有它的标题。请手动切回 {app}。"}
    kind, hwnd = match_window(list_windows() if windows is None else windows, process, title)
    if hwnd is not None:
        if front(hwnd):
            return {"ok": True, "message": f"已切到「{head}」，接着来。"}
        return {"ok": False, "message": f"找到了「{head}」，但 Windows 不允许直接切换：它正在任务栏闪烁，点一下就回去了。"}
    if kind == "app":
        return {"ok": False, "message": f"{app} 还开着，但「{head}」那个窗口已经关了。请在 {app} 里重新打开它继续。"}
    return {"ok": False, "message": f"窗口已关闭。请手动打开 {app}，继续处理「{head}」。"}


# ---------------------------------------------------------------------------
# 数据源：真实数据 / 演示数据
# ---------------------------------------------------------------------------
def _mins(sec: float | None) -> int | None:
    return None if sec is None else max(0, round(sec / 60))


class RealSource:
    """读本机的 timeline.db、profile.json、reminders.jsonl、feedback.jsonl。
    notifier / levels：在记录器里运行时传入（能看到实时的静音、冷却状态，能一键静音）；独立模式为 None。"""

    demo = False

    def __init__(self, notifier=None, levels=None, db_path=None,
                 events_path: Path = journal.EVENTS_PATH, feedback_path: Path = journal.FEEDBACK_PATH,
                 recorder_running=None):
        from tracker import DB_PATH
        self.notifier, self.levels = notifier, levels
        self.db_path = Path(db_path or DB_PATH)
        self.events_path, self.feedback_path = events_path, feedback_path
        self.recorder_running = recorder_running
        self._baseline: tuple[str, dict | None] | None = None
        self._lock = threading.Lock()

    # -- 状态 ---------------------------------------------------------------
    def _status(self, now: float) -> dict:
        from levels import enabled_levels
        from tracker import is_running, last_write_age, profile_state
        if self.notifier is not None:
            running = True                       # 就在记录器里运行
        elif self.recorder_running is not None:
            running = self.recorder_running       # 测试用
        else:
            running = is_running()
        st = {"running": bool(running), "last_write_age": last_write_age(self.db_path),
              "levels": sorted(self.levels if self.levels is not None else enabled_levels()),
              "profile": profile_state(), "can_control": self.notifier is not None,
              "mute_until": None, "cooldown_until": None, "quiet": None}
        if self.notifier is not None:
            n = self.notifier.status()
            st["mute_until"] = now + n["mute_left"] if n["mute_left"] > 0 else None
            st["cooldown_until"] = now + n["cooldown_left"] if n["cooldown_left"] > 0 else None
        try:
            from quiet import quiet_reason
            st["quiet"] = quiet_reason()
        except Exception:  # noqa: BLE001
            pass
        return st

    def _baseline_for(self, day: datetime) -> dict | None:
        """平时基线要读 14 天数据，一天只算一次。"""
        key = day.strftime("%Y-%m-%d")
        if self._baseline is None or self._baseline[0] != key:
            try:
                from habits import baseline_for
                self._baseline = (key, baseline_for(day))
            except Exception:  # noqa: BLE001
                self._baseline = (key, None)
        return self._baseline[1]

    def _today_and_now(self, now: float) -> tuple[dict, dict, list[dict]]:
        from assistant import app_label, exempt_targets, find_return_breakpoint, load_profile, main_title, window_info
        from canvas import analyze
        from insights import FocusBlock, Segment, absorb_passive, build_focus_blocks, load_segments
        from tracker import open_db
        day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
        start = day.timestamp()
        if not self.db_path.exists():
            return {"focus_min": 0, "baseline_min": None, "interruptions": 0, "away_min": 0}, {}, []
        conn = open_db(self.db_path)
        try:
            segs = load_segments(conn, min(start, now - 3 * 3600))
        finally:
            conn.close()
        today = [Segment(max(s.start, start), min(s.end, now), s.state, s.process, s.title)
                 for s in segs if s.end > start]
        report = analyze(build_focus_blocks(today), day)
        base = self._baseline_for(day)
        today_card = {"focus_min": _mins(report.focus_sec), "away_min": _mins(report.away_sec),
                      "interruptions": report.total_interruptions,
                      "baseline_min": _mins(base["focus_sec"]) if base else None}

        # 此刻 + 刚才的断点（和 L1–L4 同一套口径）
        recent = absorb_passive([s for s in segs if s.end >= now - 3 * 3600])
        blocks = build_focus_blocks(recent)
        now_card: dict = {}
        if blocks:
            last = blocks[-1]
            now_card["last_seen"] = last.end
            if last.state == "active":
                now_card["current"] = window_info(last, last.end - last.start)
            blocks.append(FocusBlock("idle", "[现在]", "", now, now, 0.0))
            found = find_return_breakpoint(blocks, exempt_targets(load_profile()))
            if found is not None:
                bp = found[0]
                if last.state == "active" and bp.key == last.key:
                    now_card["session_min"] = _mins(bp.active_sec)
                else:
                    now_card["breakpoint"] = {**window_info(bp), "end": bp.end}

        cur_key = (blocks[-2].process, blocks[-2].title) if len(blocks) >= 2 else None
        leftovers = []
        for lo in report.leftovers[:4]:
            blk = max(lo.task.blocks, key=lambda b: b.end)
            if (blk.process, blk.title) == cur_key:
                continue
            leftovers.append({"process": blk.process, "app": app_label(blk.process), "title": blk.title,
                              "name": main_title(lo.task.name) or lo.task.name,
                              "minutes": _mins(lo.task.active_sec), "stopped_at": lo.stopped_at,
                              "cut_by": lo.cut_by})
        return today_card, now_card, leftovers[:3]

    def state(self, now: float | None = None) -> dict:
        now = now or time.time()
        with self._lock:                       # 同时开了好几个标签页也只算一份，不叠加 CPU
            today, now_card, leftovers = self._today_and_now(now)
            events = journal.load_events(100, self.events_path)
            fb = journal.load_feedback(self.feedback_path)
        for e in events:
            if e["id"] in fb:
                e["feedback"] = fb[e["id"]]
        return {"mode": "live" if self.notifier is not None else "standalone", "now": now,
                "status": self._status(now), "today": today, "now_card": now_card,
                "leftovers": leftovers, "events": events}

    # -- 动作 ---------------------------------------------------------------
    def feedback(self, event_id: str, verdict: str, work_tools: list[str]) -> dict:
        event = next((e for e in journal.load_events(500, self.events_path) if e["id"] == event_id), None)
        if event is None:
            return {"ok": False, "message": "找不到这条提醒（可能太旧，已被清理）。"}
        tools = [t for t in work_tools if t in (event.get("targets") or [])]
        fb = journal.record_feedback(event_id, verdict, event, tools, self.feedback_path)
        msg = {"accurate": "收到：这条提醒是准的。", "wrong": "收到：这条不准。",
               "annoying": "收到：这条打扰到你了，之后会据此调阈值。"}[verdict]
        if tools:
            msg += f"已记下「{'、'.join(tools)}」是你的工作工具，第二版会据此建议把它加入白名单。"
        return {"ok": True, "message": msg, "feedback": fb}

    def mute(self, minutes: float | None, until_tonight: bool, off: bool) -> dict:
        if self.notifier is None:
            return {"ok": False, "message": "记录器没有在运行，本来就不会提醒。"}
        if off:
            self.notifier.unmute()
            return {"ok": True, "message": "已取消静音，提醒恢复。"}
        if until_tonight:
            now = datetime.now()
            seconds = ((now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) - now).total_seconds()
            self.notifier.mute(seconds)
            return {"ok": True, "message": "今天不再提醒，明天 0 点自动恢复。"}
        self.notifier.mute(float(minutes or 60) * 60)
        return {"ok": True, "message": f"已静音 {minutes:g} 分钟。"}

    def focus(self, process: str, title: str, app: str) -> dict:
        return focus_breakpoint(process, title, app)


class DemoSource:
    """虚构数据：所有场景一次看全，也用来给 README 截图。不读也不写任何真实文件。"""

    demo = True

    def __init__(self):
        self.fb: dict[str, dict] = {}
        self.muted_until: float | None = None

    def state(self, now: float | None = None) -> dict:
        now = now or time.time()
        hm = lambda m: datetime.fromtimestamp(now - m * 60).strftime("%H:%M")   # noqa: E731
        code = {"process": "Code.exe", "app": "VS Code", "title": "router.ts - atlas-app - Visual Studio Code"}
        events = [
            {"id": "demo-1", "at": now - 4 * 60, "kind": "remind", "level": 1, "source": "deepseek-flash",
             "title": "Work Trail · 护卫模式", "guard": ["黄金时段", "微信"],
             "message": "黄金时段还剩 40 分钟，微信先放放：接着在 VS Code 写 router.ts 的懒加载。",
             "why": "你离开断点约 31 分钟后回到电脑前。离开前在「router.ts」上连续投入了 42 分钟，是被微信拉走的。"
                    "此刻在你的黄金时段（09:30-11:30），还剩约 40 分钟。微信是你平时进去不容易回来的软件。",
             "path": f"{hm(35)} 离开「router.ts」 → 微信 9 分钟 → 离开电脑 22 分钟",
             "breakpoint": {**code, "minutes": 42, "end": now - 35 * 60},
             "related": [{"process": "msedge.exe", "app": "Edge", "title": "Lazy loading · React Router 文档 - Microsoft Edge", "minutes": 8},
                         {"process": "Code.exe", "app": "VS Code", "title": "routes.test.ts - atlas-app - Visual Studio Code", "minutes": 6}],
             "targets": ["微信"]},
            {"id": "demo-2", "at": now - 52 * 60, "kind": "blocked", "level": 2, "title": "防社死拦下",
             "message": "有一条 L2 提醒没发出去",
             "why": "正在开会：腾讯会议正在使用麦克风。等这个状态结束，该提醒的还会提醒。",
             "breakpoint": {"process": "Code.exe", "app": "VS Code", "title": "invoice.py - billing-api - Visual Studio Code",
                            "minutes": 26, "end": now - 70 * 60},
             "targets": ["微信"]},
            {"id": "demo-3", "at": now - 78 * 60, "kind": "silent", "level": 4, "title": "L4 无声退下",
             "message": "没有发通知：静音 60 分钟，这个断点不再催",
             "why": "提醒过「invoice.py」之后，又过了 15 分钟你仍在分心目标里。再催只会更烦，所以安静退下，等你自己回来。",
             "path": f"{hm(108)} 离开「invoice.py」 → 微博 24 分钟 → 微信 6 分钟",
             "breakpoint": {"process": "Code.exe", "app": "VS Code", "title": "invoice.py - billing-api - Visual Studio Code",
                            "minutes": 26, "end": now - 108 * 60},
             "targets": ["微博", "微信"]},
            {"id": "demo-4", "at": now - 93 * 60, "kind": "remind", "level": 2, "source": "deepseek-flash",
             "title": "Work Trail · 防漂提醒",
             "message": "离开 invoice.py 15 分钟了，杂事处理完的话，切回来把对账逻辑收个尾。",
             "why": "你在「invoice.py」上投入了 26 分钟，之后滑走了 15 分钟，主要在微博 12 分钟、微信 3 分钟，此刻还在那里。",
             "path": f"{hm(108)} 离开「invoice.py」 → 微博 12 分钟 → 微信 3 分钟",
             "breakpoint": {"process": "Code.exe", "app": "VS Code", "title": "invoice.py - billing-api - Visual Studio Code",
                            "minutes": 26, "end": now - 108 * 60},
             "related": [{"process": "Code.exe", "app": "VS Code", "title": "ledger.py - billing-api - Visual Studio Code", "minutes": 7}],
             "targets": ["微博", "微信"]},
            {"id": "demo-5", "at": now - 190 * 60, "kind": "remind", "level": 4, "source": "本地规则",
             "title": "Work Trail · 专注熔断",
             "message": "过去40分钟「季度复盘.docx」被微信打断了3次。别硬撑着来回切了，先把消息集中回完或歇会儿，我静音1小时。",
             "why": "过去 40 分钟里，你从微信回到正事 3 次，每次都超过 1 分钟。来回切最耗神，所以先静音 1 小时。",
             "breakpoint": {"process": "wps.exe", "app": "WPS", "title": "季度复盘.docx - WPS Office", "minutes": None,
                            "end": now - 190 * 60},
             "targets": ["微信"]},
            {"id": "demo-6", "at": now - 26 * 3600, "kind": "remind", "level": 3, "source": "deepseek-flash",
             "title": "Work Trail · 心流护卫",
             "message": "刚专注了 38 分钟，B 站平时进去不容易回来，速战速决，接着调 cache.go 的过期策略。",
             "why": "你刚在「cache.go」上专注了 38 分钟，进了平时不容易抽身的哔哩哔哩已经 5 分钟。",
             "path": "离开「cache.go」 → 哔哩哔哩 5 分钟",
             "breakpoint": {"process": "Code.exe", "app": "VS Code", "title": "cache.go - edge-proxy - Visual Studio Code",
                            "minutes": 38, "end": now - 26 * 3600 - 5 * 60},
             "targets": ["哔哩哔哩"]},
        ]
        for e in events:
            if e["id"] in self.fb:
                e["feedback"] = self.fb[e["id"]]
        events[3].setdefault("feedback", {"verdict": "accurate"})
        return {
            "mode": "demo", "now": now,
            "status": {"running": True, "last_write_age": 4, "levels": [1, 2, 3, 4],
                       "profile": "已生效（21 个有效工作日，置信度 高）", "can_control": True,
                       "mute_until": self.muted_until if self.muted_until and self.muted_until > now else None,
                       "cooldown_until": now + 11 * 60, "quiet": None},
            "today": {"focus_min": 222, "baseline_min": 195, "interruptions": 23, "away_min": 65},
            "now_card": {"current": {"process": "Weixin.exe", "app": "微信", "title": "（聊天窗口）", "minutes": 3},
                         "last_seen": now,
                         "breakpoint": {**code, "minutes": 42, "end": now - 3 * 60}},
            "leftovers": [
                {"process": "Code.exe", "app": "VS Code", "title": "invoice.py - billing-api - Visual Studio Code",
                 "name": "invoice.py", "minutes": 26, "stopped_at": now - 108 * 60, "cut_by": "微博"},
                {"process": "wps.exe", "app": "WPS", "title": "季度复盘.docx - WPS Office",
                 "name": "季度复盘.docx", "minutes": 34, "stopped_at": now - 170 * 60, "cut_by": "离开电脑"}],
            "events": events,
        }

    def feedback(self, event_id: str, verdict: str, work_tools: list[str]) -> dict:
        self.fb[event_id] = {"verdict": verdict, "work_tools": work_tools}
        return {"ok": True, "message": "演示模式：反馈只在这个页面里生效，不会写进文件。", "feedback": self.fb[event_id]}

    def mute(self, minutes: float | None, until_tonight: bool, off: bool) -> dict:
        self.muted_until = None if off else time.time() + (8 * 3600 if until_tonight else float(minutes or 60) * 60)
        return {"ok": True, "message": "演示模式：静音只是做个样子，不影响真实的记录器。"}

    def focus(self, process: str, title: str, app: str) -> dict:
        from assistant import main_title
        return {"ok": True, "message": f"演示模式：真实使用时会把「{main_title(title)}」切到前台。"}


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, token: str, source, demo_source=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.token, self.source = token, source
        self.demo_source = demo_source or DemoSource()
        self.port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        self.last_hit = time.monotonic()


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "WorkTrail"
    sys_version = ""

    def log_message(self, *args) -> None:      # 后台运行没有控制台，也不需要访问日志
        pass

    # -- 工具 ---------------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
                             "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _deny(self, code: int = 403, msg: str = "forbidden") -> None:
        self._json({"ok": False, "message": msg}, code)

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self.server.allowed_hosts

    def _token_ok(self, given: str | None) -> bool:
        return bool(given) and hmac.compare_digest(given.encode(), self.server.token.encode())

    def _source(self, query: dict):
        return self.server.demo_source if (self.server.source.demo or query.get("demo") == ["1"]) else self.server.source

    # -- 路由 ---------------------------------------------------------------
    def do_GET(self) -> None:
        self.server.last_hit = time.monotonic()
        if not self._host_ok():
            return self._deny(421, "bad host")
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/health":
            return self._json({"ok": True, "app": "worktrail"})
        if url.path == "/":
            if not self._token_ok((query.get("t") or [""])[0]):
                return self._send(403, LOCKED_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if url.path == "/api/state":
            if not self._token_ok(self.headers.get("X-WT-Token")):
                return self._deny()
            try:
                return self._json(self._source(query).state())
            except Exception as exc:  # noqa: BLE001  数据出问题也给页面一个能显示的错误，不让线程崩
                return self._json({"ok": False, "message": f"读取数据失败：{type(exc).__name__}"}, 500)
        return self._deny(404, "not found")

    def do_POST(self) -> None:
        self.server.last_hit = time.monotonic()
        if not self._host_ok():
            return self._deny(421, "bad host")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.allowed_origins:
            return self._deny()
        if not self._token_ok(self.headers.get("X-WT-Token")):
            return self._deny()
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._deny(415, "json only")
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > MAX_BODY:
                return self._deny(413, "too large")
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._deny(400, "bad json")
        url = urlparse(self.path)
        src = self._source(parse_qs(url.query))
        try:
            if url.path == "/api/feedback":
                verdict = body.get("verdict")
                if verdict not in journal.VERDICTS or not isinstance(body.get("id"), str):
                    return self._deny(400, "bad feedback")
                tools = [str(x) for x in body.get("work_tools") or [] if isinstance(x, str)][:10]
                return self._json(src.feedback(body["id"], verdict, tools))
            if url.path == "/api/mute":
                minutes = body.get("minutes")
                if minutes is not None and not (isinstance(minutes, (int, float)) and 0 < minutes <= 24 * 60):
                    return self._deny(400, "bad minutes")
                return self._json(src.mute(minutes, bool(body.get("tonight")), bool(body.get("off"))))
            if url.path == "/api/focus":
                return self._json(src.focus(str(body.get("process") or ""), str(body.get("title") or ""),
                                            str(body.get("app") or "")))
        except Exception as exc:  # noqa: BLE001
            return self._json({"ok": False, "message": f"操作失败：{type(exc).__name__}"}, 500)
        return self._deny(404, "not found")


def make_server(source, port: int | None = None, token: str | None = None) -> Server:
    """默认端口被占用就往后试，再不行让系统分配。"""
    token = token or load_token()
    ports = [port] if port is not None else [DEFAULT_PORT + i for i in range(PORT_TRIES)] + [0]
    last: OSError | None = None
    for p in ports:
        try:
            return Server(p, token, source)
        except OSError as exc:
            last = exc
    raise last or OSError("没有可用端口")


# ---------------------------------------------------------------------------
# 在记录器里运行 / 独立运行
# ---------------------------------------------------------------------------
def start_background(notifier, levels) -> Server | None:
    """记录器启动时调用：起守护线程，把端口写进 ui.json（通知按钮据此生成链接）。出任何错都只是没有工作台。"""
    try:
        server = make_server(RealSource(notifier, levels))
    except Exception as exc:  # noqa: BLE001
        print(f"[提示] 工作台没能启动，记录照常：{exc!r}", file=sys.stderr, flush=True)
        return None
    threading.Thread(target=server.serve_forever, name="worktrail-ui", daemon=True).start()
    try:
        journal.UI_STATE_PATH.write_text(json.dumps({"port": server.port, "pid": os.getpid()}), encoding="utf-8")
    except OSError:
        pass
    return server


def stop_background(server: Server | None) -> None:
    if server is None:
        return
    try:
        server.shutdown()
        server.server_close()
    except Exception:  # noqa: BLE001
        pass
    try:
        state = json.loads(journal.UI_STATE_PATH.read_text(encoding="utf-8"))
        if state.get("pid") == os.getpid():
            journal.UI_STATE_PATH.unlink()
    except Exception:  # noqa: BLE001
        pass


def running_url(demo: bool = False) -> str | None:
    """记录器里的工作台还活着吗？活着就返回它的地址。"""
    try:
        state = json.loads(journal.UI_STATE_PATH.read_text(encoding="utf-8"))
        port = int(state["port"])
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.5) as r:
            if json.loads(r.read()).get("app") != "worktrail":
                return None
        return page_url(port, load_token(), demo)
    except Exception:  # noqa: BLE001
        return None


def serve_standalone(demo: bool = False, open_browser: bool = True, idle_exit: float = STANDALONE_IDLE) -> None:
    """记录器没在跑时：临时起一个前台工作台（只读，不能静音），没人访问 idle_exit 秒后自动退出。"""
    from tracker import is_running
    server = make_server(DemoSource() if demo else RealSource())
    url = page_url(server.port, server.token, demo)
    if demo:
        head = "演示模式：全部是虚构数据。"
    elif is_running():
        head = ("记录器在运行，但它没有内置工作台（可能是更新代码前启动的旧版本）："
                "先临时打开一个只读的。运行 python tracker.py stop 再 start 之后就是完整版。")
    else:
        head = "记录器没有在运行：临时打开工作台（只能看，不能静音；要恢复记录请运行 python tracker.py start）。"
    print(head
          + f"\n  地址：http://127.0.0.1:{server.port}/（已在浏览器打开）"
          + f"\n  {idle_exit / 60:.0f} 分钟没人访问会自动退出，也可以按 Ctrl+C 结束。", flush=True)
    if open_browser:
        webbrowser.open(url)
    server.timeout = min(5.0, idle_exit)
    try:
        while time.monotonic() - server.last_hit < idle_exit:
            server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def open_ui(demo: bool = False) -> None:
    """tracker.py ui：记录器里的工作台活着就直接打开，否则临时起一个。"""
    url = running_url(demo)
    if url:
        webbrowser.open(url)
        print("已在浏览器打开工作台。")
        return
    serve_standalone(demo)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
LOCKED_PAGE = """<!doctype html><meta charset="utf-8"><title>Work Trail</title>
<body style="font:15px system-ui;background:#0d1117;color:#c9d1d9;display:grid;place-items:center;height:90vh">
<div style="text-align:center"><h2>这个链接打不开工作台</h2>
<p>工作台只接受带本机令牌的链接。请用开始菜单里的 Work Trail，或运行 <code>python tracker.py ui</code> 打开。</p></div>"""

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Work Trail · 工作台</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%2312161d'/%3E%3Cpath d='M7 21 L13 11 L18 18 L21 14 L25 21' fill='none' stroke='%2339c5cf' stroke-width='2.6' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<style>
:root{
  --bg:#0b0e13; --bg2:#10141b; --card:#131821; --card2:#171d27; --line:#232b38; --line2:#2d3746;
  --tx:#e6ebf2; --tx2:#a7b1c0; --tx3:#6f7b8c;
  --l1:#39c5cf; --l2:#e3b341; --l3:#a78bfa; --l4:#f47067; --ok:#3fb950; --warn:#d29922; --mute:#8b949e;
  --acc:#39c5cf; --shadow:0 1px 0 rgba(255,255,255,.03) inset, 0 8px 24px rgba(0,0,0,.25);
  --mono:"Cascadia Code","JetBrains Mono",Consolas,ui-monospace,monospace;
}
@media (prefers-color-scheme: light){
  :root{ --bg:#f5f7fa; --bg2:#eef1f5; --card:#ffffff; --card2:#f8fafc; --line:#e3e8ef; --line2:#d5dce6;
    --tx:#18202b; --tx2:#4a5566; --tx3:#8592a3; --l1:#0e9aa7; --l2:#b7791f; --l3:#7c5cdb; --l4:#d64545;
    --ok:#1f9d3a; --warn:#b7791f; --mute:#7a8594; --acc:#0e9aa7; --shadow:0 1px 2px rgba(16,24,40,.05), 0 6px 18px rgba(16,24,40,.06); }
}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.6 system-ui,"Segoe UI","Microsoft YaHei UI","PingFang SC",sans-serif;-webkit-font-smoothing:antialiased}
body{min-height:100vh;background:radial-gradient(1200px 500px at 85% -10%,color-mix(in srgb,var(--acc) 9%,transparent),transparent 60%),var(--bg)}
button{font:inherit;color:inherit;cursor:pointer}
.wrap{max-width:1180px;margin:0 auto;padding:22px 24px 40px}
.top{display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-weight:650;font-size:16px;letter-spacing:.2px}
.brand svg{width:26px;height:26px}
.brand small{font-weight:500;color:var(--tx3);font-size:13px}
.pills{display:flex;gap:8px;flex-wrap:wrap;flex:1}
.pill{display:inline-flex;align-items:center;gap:7px;padding:4px 11px;border:1px solid var(--line);border-radius:999px;background:var(--card);color:var(--tx2);font-size:12.5px;white-space:nowrap}
.dot{width:7px;height:7px;border-radius:50%;background:var(--mute)}
.dot.ok{background:var(--ok);box-shadow:0 0 0 3px color-mix(in srgb,var(--ok) 22%,transparent);animation:pulse 2.4s infinite}
.dot.warn{background:var(--warn)} .dot.bad{background:var(--l4)}
@keyframes pulse{50%{box-shadow:0 0 0 6px color-mix(in srgb,var(--ok) 0%,transparent)}}
.ctl{display:flex;gap:6px;align-items:center}
.btn{border:1px solid var(--line2);background:var(--card);padding:5px 12px;border-radius:8px;font-size:12.5px;color:var(--tx2);transition:.15s}
.btn:hover{border-color:var(--acc);color:var(--tx)}
.btn.primary{background:color-mix(in srgb,var(--acc) 16%,var(--card));border-color:color-mix(in srgb,var(--acc) 55%,var(--line2));color:var(--tx)}
.btn.primary:hover{background:color-mix(in srgb,var(--acc) 26%,var(--card))}
.btn[disabled]{opacity:.45;cursor:not-allowed}
.btn.on{border-color:var(--acc);color:var(--acc)}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:20px 0 18px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px;box-shadow:var(--shadow)}
.kpi .k{color:var(--tx3);font-size:12px}
.kpi .v{font:600 22px/1.3 var(--mono);margin-top:2px}
.kpi .s{color:var(--tx3);font-size:12px}
.grid{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr);gap:18px;align-items:start}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow)}
.card>header{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--line)}
.card>header h2{margin:0;font-size:13px;font-weight:600;letter-spacing:.6px;color:var(--tx2);text-transform:uppercase}
.card>header .sp{flex:1}
.body{padding:18px}
.col{display:flex;flex-direction:column;gap:18px}
.badge{display:inline-flex;align-items:center;gap:5px;font:600 11.5px/1 var(--mono);padding:4px 8px;border-radius:6px;border:1px solid;white-space:nowrap}
.lv1{color:var(--l1);border-color:color-mix(in srgb,var(--l1) 40%,transparent);background:color-mix(in srgb,var(--l1) 10%,transparent)}
.lv2{color:var(--l2);border-color:color-mix(in srgb,var(--l2) 40%,transparent);background:color-mix(in srgb,var(--l2) 10%,transparent)}
.lv3{color:var(--l3);border-color:color-mix(in srgb,var(--l3) 40%,transparent);background:color-mix(in srgb,var(--l3) 10%,transparent)}
.lv4{color:var(--l4);border-color:color-mix(in srgb,var(--l4) 40%,transparent);background:color-mix(in srgb,var(--l4) 10%,transparent)}
.k-remind{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 35%,transparent)}
.k-blocked{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 40%,transparent)}
.k-silent{color:var(--mute);border-color:var(--line2);border-style:dashed}
.meta{color:var(--tx3);font-size:12.5px}
.quote{font-size:19px;line-height:1.55;font-weight:550;margin:14px 0 6px;padding-left:14px;border-left:3px solid var(--acc)}
.why{color:var(--tx2);margin:10px 0 0}
.sec{margin-top:18px}
.sec h3{margin:0 0 8px;font-size:12px;color:var(--tx3);font-weight:600;letter-spacing:.5px}
.bp{display:flex;gap:14px;align-items:center;padding:14px;border:1px solid var(--line);border-radius:12px;background:var(--card2)}
.app{font:600 11.5px/1 var(--mono);padding:5px 8px;border-radius:6px;background:var(--bg2);border:1px solid var(--line);color:var(--tx2);white-space:nowrap}
.bp .t{flex:1;min-width:0}
.bp .t b{display:block;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bp .t span{color:var(--tx3);font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:block}
.path{display:flex;flex-wrap:wrap;gap:6px;align-items:center;font:12.5px/1.4 var(--mono);color:var(--tx2)}
.path i{font-style:normal;padding:4px 9px;border-radius:6px;background:var(--bg2);border:1px solid var(--line)}
.path em{font-style:normal;color:var(--tx3)}
.rel{display:flex;flex-direction:column;gap:6px}
.rel div{display:flex;gap:10px;align-items:center;font-size:13px;color:var(--tx2)}
.rel div span:last-child{margin-left:auto;color:var(--tx3);font:12px var(--mono)}
.rel .tt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fb{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.fb .btn.sel{border-color:var(--acc);color:var(--acc);background:color-mix(in srgb,var(--acc) 10%,var(--card))}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.chip{border:1px dashed var(--line2);background:transparent;border-radius:999px;padding:4px 11px;font-size:12.5px;color:var(--tx2)}
.chip.sel{border-style:solid;border-color:var(--ok);color:var(--ok)}
.back{background:none;border:0;color:var(--tx3);font-size:12.5px;padding:0}
.back:hover{color:var(--acc)}
.empty{color:var(--tx3);text-align:center;padding:26px 10px}
.list{max-height:calc(100vh - 230px);overflow:auto}
.item{display:grid;grid-template-columns:3px 1fr;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line);cursor:pointer;transition:background .12s}
.item:hover{background:var(--card2)} .item.sel{background:color-mix(in srgb,var(--acc) 7%,var(--card))}
.item .rail{border-radius:3px}
.item .h{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.item .h .meta{margin-left:auto}
.item p{margin:6px 0 0;color:var(--tx2);font-size:13px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.item .fbm{font-size:11.5px;color:var(--tx3);margin-top:4px}
.tabs{display:flex;gap:4px}
.tab{border:0;background:none;color:var(--tx3);font-size:12.5px;padding:3px 8px;border-radius:6px}
.tab.on{background:var(--bg2);color:var(--tx)}
.lo{display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px dashed var(--line)}
.lo:last-child{border-bottom:0}
.lo .t{flex:1;min-width:0}
.lo .t b{font-weight:600}
.lo .t span{display:block;color:var(--tx3);font-size:12.5px}
footer{display:flex;gap:14px;align-items:center;margin-top:22px;color:var(--tx3);font-size:12.5px;flex-wrap:wrap}
footer .sp{flex:1}
.switch{display:inline-flex;align-items:center;gap:8px;cursor:pointer;user-select:none}
.switch .tr{width:30px;height:17px;border-radius:999px;background:var(--line2);position:relative;transition:.15s}
.switch .tr::after{content:"";position:absolute;top:2px;left:2px;width:13px;height:13px;border-radius:50%;background:var(--card);transition:.15s}
.switch.on .tr{background:var(--acc)} .switch.on .tr::after{left:15px}
.demo-flag{display:none;font:600 11px var(--mono);color:var(--l2);border:1px solid color-mix(in srgb,var(--l2) 45%,transparent);border-radius:6px;padding:3px 7px}
.is-demo .demo-flag{display:inline-block}
.snack{position:fixed;left:50%;bottom:26px;transform:translate(-50%,20px);opacity:0;background:var(--card2);border:1px solid var(--line2);box-shadow:var(--shadow);padding:10px 16px;border-radius:10px;font-size:13px;transition:.2s;pointer-events:none;max-width:min(620px,90vw)}
.snack.show{opacity:1;transform:translate(-50%,0)}
.err{color:var(--l4)}
@media (max-width:900px){.grid{grid-template-columns:1fr}.kpis{grid-template-columns:repeat(2,1fr)}.list{max-height:none}}
</style>
</head>
<body>
<div class="wrap" id="app">
  <div class="top">
    <div class="brand">
      <svg viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="var(--card2)" stroke="var(--line2)"/><path d="M7 21 L13 11 L18 18 L21 14 L25 21" fill="none" stroke="var(--acc)" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
      Work Trail <small>工作台</small> <span class="demo-flag">DEMO · 虚构数据</span>
    </div>
    <div class="pills" id="pills"></div>
    <div class="ctl" id="ctl">
      <button class="btn" data-mute="30">静音 30 分钟</button>
      <button class="btn" data-mute="60">1 小时</button>
      <button class="btn" data-mute="tonight">今天别提醒</button>
      <button class="btn" data-mute="off" id="unmute" hidden>取消静音</button>
    </div>
  </div>
  <section class="kpis" id="kpis"></section>
  <main class="grid">
    <div class="col">
      <article class="card" id="hero"></article>
      <article class="card" id="leftovers"></article>
    </div>
    <article class="card">
      <header><h2>往期提醒</h2><span class="sp"></span>
        <div class="tabs" id="tabs">
          <button class="tab on" data-f="all">全部</button>
          <button class="tab" data-f="remind">发出的</button>
          <button class="tab" data-f="quiet">没出声的</button>
        </div>
      </header>
      <div class="list" id="history"></div>
    </article>
  </main>
  <footer>
    <span>🔒 数据只在本机 · 127.0.0.1 · 不上传任何内容</span>
    <span id="mode"></span><span class="sp"></span>
    <label class="switch" id="demoSwitch"><span class="tr"></span>演示数据</label>
  </footer>
</div>
<div class="snack" id="snack"></div>
<script>
"use strict";
const Q = new URLSearchParams(location.search);
const TOKEN = Q.get("t") || "";
const DEMO = Q.get("demo") === "1";
const LV = {1:"L1 回归唤醒",2:"L2 防漂",3:"L3 心流护卫",4:"L4 专注熔断"};
const KIND = {remind:"已提醒", blocked:"被拦下", silent:"没出声"};
const VERD = {accurate:"准", wrong:"不准", annoying:"打扰我了"};
let S = null, sel = null, filter = "all", firstLoad = true;

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const hm = (ts) => new Date(ts * 1000).toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit", hour12:false});
const dur = (m) => m == null ? "—" : (m >= 60 ? `${Math.floor(m/60)}h ${String(m%60).padStart(2,"0")}m` : `${m}m`);
function ago(ts){
  const s = Math.max(0, S.now - ts), m = Math.round(s/60);
  if (s < 60) return "刚刚";
  if (m < 60) return `${m} 分钟前`;
  const d = new Date(ts*1000), n = new Date(S.now*1000);
  const sameDay = d.toDateString() === n.toDateString();
  if (sameDay) return `今天 ${hm(ts)}`;
  const y = new Date(n); y.setDate(n.getDate()-1);
  if (d.toDateString() === y.toDateString()) return `昨天 ${hm(ts)}`;
  return `${d.getMonth()+1}月${d.getDate()}日 ${hm(ts)}`;
}
function shortTitle(t){ for (const sep of [" - "," — "," | "," – "]) if ((t||"").includes(sep)) return t.split(sep)[0].trim(); return (t||"").trim(); }
function snack(msg, bad){ const el = $("snack"); el.textContent = msg; el.className = "snack show" + (bad ? " err" : ""); clearTimeout(snack.t); snack.t = setTimeout(() => el.className = "snack", 3800); }

async function api(path, body){
  const sep = path.includes("?") ? "&" : "?";
  const opt = {headers:{"X-WT-Token":TOKEN}};
  if (body !== undefined){ opt.method = "POST"; opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(path + (DEMO ? sep + "demo=1" : ""), opt);
  const j = await r.json().catch(() => ({ok:false, message:"响应无法解析"}));
  if (!r.ok && j.ok === undefined) j.ok = false;
  return j;
}

// ---------- 顶部 ----------
function renderTop(){
  const st = S.status, pills = [];
  if (st.running){
    const age = st.last_write_age;
    const stale = age != null && age > 60;
    pills.push(`<span class="pill"><span class="dot ${stale ? "warn" : "ok"}"></span>${stale ? `记录器在跑，但 ${Math.round(age/60)} 分钟没写入` : `正常记录中${age != null ? ` · ${Math.round(age)} 秒前落库` : ""}`}</span>`);
  } else {
    pills.push(`<span class="pill"><span class="dot bad"></span>记录器未运行 · 运行 python tracker.py start 恢复</span>`);
  }
  if (st.mute_until) pills.push(`<span class="pill"><span class="dot warn"></span>静音中 · 至 ${hm(st.mute_until)}</span>`);
  else if (st.cooldown_until) pills.push(`<span class="pill"><span class="dot"></span>冷却中 · 至 ${hm(st.cooldown_until)}（两条提醒至少隔 15 分钟）</span>`);
  if (st.quiet) pills.push(`<span class="pill"><span class="dot warn"></span>防社死生效：${esc(st.quiet)}</span>`);
  pills.push(`<span class="pill">${st.levels.length ? "提醒 " + st.levels.map(n => "L"+n).join(" ") : "只记录，不提醒"}</span>`);
  $("pills").innerHTML = pills.join("");
  for (const b of document.querySelectorAll("[data-mute]")){
    b.disabled = !st.can_control;
    b.title = st.can_control ? "" : "记录器没有在运行，本来就不会提醒";
  }
  $("unmute").hidden = !st.mute_until;
  $("mode").textContent = S.mode === "standalone" ? "· 临时工作台（记录器未运行，只读）" : "";

  const t = S.today, ev = S.events.filter(e => new Date(e.at*1000).toDateString() === new Date(S.now*1000).toDateString());
  const quiet = ev.filter(e => e.kind !== "remind").length;
  const diff = t.baseline_min != null ? t.focus_min - t.baseline_min : null;
  $("kpis").innerHTML = [
    ["今日专注", dur(t.focus_min), t.baseline_min != null ? `平时 ${dur(t.baseline_min)} · ${diff >= 0 ? "多" : "少"} ${dur(Math.abs(diff))}` : "攒够 3 天后显示「平时」"],
    ["被打断", `${t.interruptions} 次`, "正事里被切走又回来的次数"],
    ["离开电脑", dur(t.away_min), "空闲、锁屏、睡眠"],
    ["今日提醒", `${ev.length - quiet} 条`, quiet ? `另有 ${quiet} 条没出声` : "没有被拦下或无声的"],
  ].map(([k,v,s]) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div><div class="s">${esc(s)}</div></div>`).join("");
}

// ---------- 读档台 ----------
function bpBox(bp, label){
  if (!bp) return "";
  const mins = bp.minutes != null ? ` · 投入 ${bp.minutes} 分钟` : "";
  const end = bp.end ? ` · ${hm(bp.end)} 停下` : "";
  return `<div class="bp"><span class="app">${esc(bp.app || bp.process)}</span>
    <div class="t"><b>${esc(shortTitle(bp.title))}</b><span>${esc(bp.title)}${mins}${end}</span></div>
    <button class="btn primary" data-focus='${esc(JSON.stringify({process:bp.process,title:bp.title,app:bp.app}))}'>${label || "回到断点"} ↗</button></div>`;
}
function pathView(p){
  if (!p) return "";
  return `<div class="path">${p.split(" → ").map(x => `<i>${esc(x)}</i>`).join("<em>→</em>")}</div>`;
}
function heroEvent(e){
  const fb = e.feedback || {}, tools = new Set(fb.work_tools || []);
  const rel = (e.related || []).map(r => `<div><span class="app">${esc(r.app || r.process)}</span><span class="tt">${esc(shortTitle(r.title))}</span><span>${r.minutes ?? ""}${r.minutes != null ? " 分钟" : ""}</span></div>`).join("");
  const chips = (e.targets || []).map(t => `<button class="chip ${tools.has(t) ? "sel" : ""}" data-tool="${esc(t)}">${tools.has(t) ? "✓ " : ""}「${esc(t)}」其实是我的工作工具</button>`).join("");
  return `<header><h2>读档台</h2><span class="badge lv${e.level}">${LV[e.level] || "提醒"}</span><span class="badge k-${e.kind}">${KIND[e.kind] || e.kind}</span>
      ${(e.guard||[]).length ? `<span class="badge lv1">护卫：${esc(e.guard.join("、"))}</span>` : ""}<span class="sp"></span>
      <button class="back" id="toNow">此刻 →</button></header>
    <div class="body">
      <div class="meta">${ago(e.at)}${e.source ? " · 措辞来自 " + esc(e.source) : ""}${e.title ? " · " + esc(e.title) : ""}</div>
      <div class="quote">${esc(e.message)}</div>
      ${e.why ? `<p class="why">${esc(e.why)}</p>` : ""}
      ${e.breakpoint ? `<div class="sec"><h3>断点</h3>${bpBox(e.breakpoint)}</div>` : ""}
      ${e.path ? `<div class="sec"><h3>打断路径</h3>${pathView(e.path)}</div>` : ""}
      ${rel ? `<div class="sec"><h3>同一段工作里还用过</h3><div class="rel">${rel}</div></div>` : ""}
      <div class="sec"><h3>这条提醒怎么样？</h3>
        <div class="fb" data-id="${esc(e.id)}">
          ${Object.entries(VERD).map(([k,v]) => `<button class="btn ${fb.verdict === k ? "sel" : ""}" data-verdict="${k}">${v}</button>`).join("")}
          <span class="meta">你的反馈只存在本机，用来调提醒的灵敏度</span>
        </div>
        ${fb.verdict === "wrong" && chips ? `<div class="chips">${chips}</div>` : ""}
      </div>
    </div>`;
}
function heroNow(){
  const n = S.now_card || {}, cur = n.current;
  let body = "";
  if (cur){
    body += `<div class="meta">现在</div>
      <div class="bp" style="margin-top:6px"><span class="app">${esc(cur.app || cur.process)}</span>
      <div class="t"><b>${esc(shortTitle(cur.title))}</b><span>在这个窗口 ${cur.minutes} 分钟${n.session_min ? ` · 已连续做正事 ${n.session_min} 分钟` : ""}</span></div></div>`;
  } else if (n.last_seen){
    body += `<div class="meta">你现在不在电脑前（最后一次记录：${hm(n.last_seen)}）</div>`;
  } else {
    body += `<div class="empty">还没有记录。运行 <code>python tracker.py start</code> 开始。</div>`;
  }
  if (n.breakpoint){
    body += `<div class="sec"><h3>刚才的断点 · 还没接上</h3>${bpBox(n.breakpoint)}</div>`;
  } else if (cur && n.session_min){
    body += `<p class="why">节奏很稳：你就在正事上，没有需要找回的断点。</p>`;
  }
  const latest = S.events.find(e => e.kind === "remind");
  if (latest) body += `<div class="sec"><h3>最近一条提醒</h3><div class="meta">${ago(latest.at)} · <a href="#e=${encodeURIComponent(latest.id)}" style="color:var(--acc)">${esc(latest.message)}</a></div></div>`;
  return `<header><h2>此刻</h2><span class="sp"></span><span class="meta">我刚才在干嘛</span></header><div class="body">${body}</div>`;
}
function renderHero(){
  const e = sel && S.events.find(x => x.id === sel);
  $("hero").innerHTML = e ? heroEvent(e) : heroNow();
}
function renderLeftovers(){
  const items = S.leftovers || [];
  $("leftovers").innerHTML = `<header><h2>今天还没接上的</h2><span class="sp"></span><span class="meta">投入 ≥10 分钟、被打断后没回去</span></header>
    <div class="body">${items.length ? items.map(l => `<div class="lo"><span class="app">${esc(l.app)}</span>
      <div class="t"><b>${esc(l.name)}</b><span>投入 ${l.minutes} 分钟 · ${hm(l.stopped_at)} ${l.cut_by === "离开电脑" ? "离开电脑" : "被" + esc(l.cut_by) + "切走"}</span></div>
      <button class="btn" data-focus='${esc(JSON.stringify({process:l.process,title:l.title,app:l.app}))}'>回到这里 ↗</button></div>`).join("")
      : `<div class="empty">都收尾了，或者今天还没有投入 10 分钟以上的事。</div>`}</div>`;
}
function renderHistory(){
  const list = S.events.filter(e => filter === "all" || (filter === "remind" ? e.kind === "remind" : e.kind !== "remind"));
  $("history").innerHTML = list.length ? list.map(e => `<div class="item ${e.id === sel ? "sel" : ""}" data-sel="${esc(e.id)}">
      <div class="rail" style="background:var(--l${e.level || 1})"></div>
      <div><div class="h"><span class="badge lv${e.level}">L${e.level}</span><span class="badge k-${e.kind}">${KIND[e.kind] || e.kind}</span><span class="meta">${ago(e.at)}</span></div>
      <p>${esc(e.kind === "remind" ? e.message : (e.why || e.message))}</p>
      ${e.feedback ? `<div class="fbm">你的反馈：${VERD[e.feedback.verdict] || ""}</div>` : ""}</div></div>`).join("")
    : `<div class="empty">${filter === "quiet" ? "没有被拦下或无声的提醒。" : "还没有提醒。离开电脑 10 分钟以上再回来，或从正事里滑走，才会出现在这里。"}</div>`;
}
function render(){ renderTop(); renderHero(); renderLeftovers(); renderHistory(); }

// ---------- 数据 ----------
function pickFromHash(){
  const h = decodeURIComponent(location.hash.slice(1));
  if (h.startsWith("e=")) return h.slice(2);
  if (h === "latest" && S) return (S.events.find(e => e.kind === "remind") || {}).id || null;
  return null;
}
async function load(){
  const j = await api("/api/state").catch(() => null);
  if (!j || j.ok === false){
    $("hero").innerHTML = `<div class="body empty err">${esc(j ? j.message : "连不上工作台。记录器可能刚停止：运行 python tracker.py ui 重新打开。")}</div>`;
    return;
  }
  S = j;
  if (firstLoad){
    firstLoad = false;
    sel = pickFromHash();
    // 自适应首屏：15 分钟内刚提醒过 → 直接读档；否则看「此刻」
    const latest = S.events.find(e => e.kind === "remind");
    if (!sel && !location.hash && latest && S.now - latest.at < 15 * 60) sel = latest.id;
  }
  document.body.classList.toggle("is-demo", S.mode === "demo");
  $("demoSwitch").classList.toggle("on", S.mode === "demo");
  render();
}
window.addEventListener("hashchange", () => { sel = pickFromHash(); render(); });

// ---------- 交互 ----------
document.addEventListener("click", async (ev) => {
  const t = ev.target.closest("button, .item, label");
  if (!t) return;
  if (t.id === "toNow"){ sel = null; history.replaceState(null, "", location.pathname + location.search); render(); return; }
  if (t.dataset.sel){ sel = t.dataset.sel; history.replaceState(null, "", "#e=" + encodeURIComponent(sel)); render(); window.scrollTo({top:0, behavior:"smooth"}); return; }
  if (t.dataset.f){ filter = t.dataset.f; for (const b of document.querySelectorAll(".tab")) b.classList.toggle("on", b === t); renderHistory(); return; }
  if (t.dataset.focus){
    const j = await api("/api/focus", JSON.parse(t.dataset.focus)).catch(() => ({ok:false, message:"没连上工作台"}));
    snack(j.message, !j.ok); return;
  }
  if (t.dataset.verdict){
    const id = t.closest(".fb").dataset.id;
    const j = await api("/api/feedback", {id, verdict:t.dataset.verdict});
    snack(j.message, !j.ok); if (j.ok) await load(); return;
  }
  if (t.dataset.tool){
    const e = S.events.find(x => x.id === sel); if (!e) return;
    const tools = new Set((e.feedback || {}).work_tools || []);
    tools.has(t.dataset.tool) ? tools.delete(t.dataset.tool) : tools.add(t.dataset.tool);
    const j = await api("/api/feedback", {id:e.id, verdict:"wrong", work_tools:[...tools]});
    snack(j.message, !j.ok); if (j.ok) await load(); return;
  }
  if (t.dataset.mute){
    const m = t.dataset.mute;
    const body = m === "off" ? {off:true} : m === "tonight" ? {tonight:true} : {minutes:Number(m)};
    const j = await api("/api/mute", body);
    snack(j.message, !j.ok); if (j.ok) await load(); return;
  }
  if (t.id === "demoSwitch"){
    const q = new URLSearchParams(location.search);
    if (DEMO) q.delete("demo"); else q.set("demo", "1");
    location.search = q.toString();
  }
});

load();
// 页面可见时每 30 秒刷新一次；切到别的标签页就不刷新（不浪费电）
setInterval(() => { if (document.visibilityState === "visible") load(); }, 30000);
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") load(); });
</script>
</body>
</html>
"""


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(description="Work Trail 工作台")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve", help="不检查记录器，直接起一个前台工作台（调试 / 截图用）")
    p.add_argument("--demo", action="store_true", help="虚构数据")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    p.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    if args.port is not None:
        global DEFAULT_PORT
        DEFAULT_PORT = args.port
    serve_standalone(args.demo, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
