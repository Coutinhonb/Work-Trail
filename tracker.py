"""
Work Trail —— Windows 工作轨迹记录器（PoC）

静默记录当前前台窗口的「进程名 + 窗口标题」及停留时长，存入同目录 timeline.db。
仅依赖 Python 标准库（ctypes 直接调用 Win32 API），无需安装第三方包。

用法：
    python tracker.py run                 # 持续记录，Ctrl+C 停止
    python tracker.py run --duration 20   # 记录 20 秒后自动停止
    python tracker.py show                # 打印最近一次会话的时间线
    python tracker.py show --all          # 打印全部时间线
    python tracker.py install             # 开机自启：登录后用 pythonw 静默运行，不显示窗口
    python tracker.py uninstall           # 取消开机自启

同一时间只允许运行一个记录器（重复启动会直接退出），避免两份记录叠在一起。
运行期间每小时检查一次长期画像（habits.py）是否过期，过期就在后台无窗口子进程里重建。
离开电脑够久（空闲/锁屏/睡眠）后回来的那一刻，自动在后台调起 assistant.py 给一句回归提醒
（右下角弹一条不抢焦点、自动消失的系统通知；同时打印在本控制台并写进 reminders.log）。
"""

from __future__ import annotations

import argparse
import os
import ctypes
import ctypes.wintypes as wt
import sqlite3
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from distractions import target as distraction_target
from title_rules import REDACTED, clean_title, is_private

DB_PATH = Path(__file__).resolve().with_name("timeline.db")
SCHEMA_VERSION = 2

# ---------------------------------------------------------------------------
# 默认参数
# ---------------------------------------------------------------------------
POLL_INTERVAL = 1.0      # 轮询间隔（秒）。1 秒一次的 Win32 调用开销可忽略不计
DEBOUNCE_POLLS = 2       # 切到别的软件：需连续出现 N 次才算真正切换（过滤 Alt+Tab 闪过的窗口）
TITLE_DEBOUNCE_POLLS = 5 # 同一软件内标题变了：需稳定 N 次才另起一段（过滤闪烁/滚动标题）
FLUSH_INTERVAL = 15.0    # 当前窗口每隔多少秒把结束时间写回数据库（防崩溃/断电丢数据）
IDLE_THRESHOLD = 300.0   # 键鼠无操作超过多少秒视为「空闲/走神」
SUSPEND_GAP = 10.0       # 两次轮询间隔超过该值，视为电脑睡眠过，切断当前片段
MAINTENANCE_INTERVAL = 3600.0  # 每小时检查一次长期画像是否需要重建（只看文件时间戳，几乎零开销）
RETURN_MIN_AWAY = 600.0   # 离开（空闲/锁屏/睡眠，空闲起点已回溯到最后一次操作）满 10 分钟，回来才算「回归」
CHILD_TIMEOUT = 180.0     # 助理子进程最多给 3 分钟（大模型 + 通知正常 1～3 秒），超时强制结束
PASSIVE_MAX = 1800.0      # 没锁屏、回来还是原窗口、不到 30 分钟 → 视为「在看没动手」，不算离开（见 _just_watching）
RETURN_COOLDOWN = 900.0   # 两次提醒（所有级别共用）至少间隔 15 分钟，免得反复打扰
GUARD_INTERVAL = 60.0     # L2–L4 分级提醒每 60 秒检查一次（切换窗口时也会检查），见 levels.py
# 锁屏/登录界面的进程。锁屏时前台窗口是它们，必须记成「离开」，否则解锁回来会被当成
# 「从锁屏窗口切到 VS Code」这种普通切换，回归提醒永远不会触发（2026-12-03 真实数据发现）。
LOCK_PROCESSES = {"lockapp.exe", "logonui.exe"}
LOCK_NAME = "[锁屏]"
MUTEX_NAME = r"Local\WorkTrail.Tracker"
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "WorkTrail"

# ---------------------------------------------------------------------------
# Win32 API 声明
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ALREADY_EXISTS = 183
IDLE_PRIORITY_CLASS = 0x00000040
ProcessPowerThrottling = 4
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1

user32.GetForegroundWindow.restype = wt.HWND
user32.GetForegroundWindow.argtypes = []
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.EnumChildWindows.restype = wt.BOOL
user32.EnumChildWindows.argtypes = [wt.HWND, WNDENUMPROC, wt.LPARAM]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


user32.GetLastInputInfo.restype = wt.BOOL
user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]

kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.GetTickCount.restype = wt.DWORD
kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.SetPriorityClass.restype = wt.BOOL
kernel32.SetPriorityClass.argtypes = [wt.HANDLE, wt.DWORD]


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [("Version", wt.ULONG), ("ControlMask", wt.ULONG), ("StateMask", wt.ULONG)]


kernel32.SetProcessInformation.restype = wt.BOOL
kernel32.SetProcessInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]


# ---------------------------------------------------------------------------
# 窗口信息采集（每一步都有兜底，绝不抛异常）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Snapshot:
    state: str            # active=正常窗口 / idle=键鼠空闲 / no_window=无前台窗口(锁屏、桌面切换等)
    process_name: str
    exe_path: str
    window_title: str     # 原始标题
    pid: int
    title_key: str = ""   # 清洗后的核心标题（见 title_rules.py）
    idle_sec: float = 0.0  # 空闲快照：判定空闲时，距最后一次键鼠操作已经过了多少秒（用来把空闲起点往回挪）

    def __post_init__(self):
        if not self.title_key:
            object.__setattr__(self, "title_key", clean_title(self.window_title))

    @property
    def key(self) -> tuple:
        """用于判断「是不是同一段工作」的标识：状态 + 进程名 + 清洗后的标题。
        pid 不参与，避免同名进程重启被误判；原始标题不参与，避免未读数/进度跳动切碎时间线。"""
        return (self.state, self.process_name, self.title_key)


_exe_cache: dict[int, str] = {}


def get_exe_path(pid: int) -> str:
    """pid -> 可执行文件完整路径；失败返回空串。"""
    if pid <= 0:
        return ""
    if pid in _exe_cache:
        return _exe_cache[pid]
    path = ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        try:
            size = wt.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                path = buf.value
        finally:
            kernel32.CloseHandle(handle)
    if len(_exe_cache) > 512:          # 防止长期运行缓存无限增长
        _exe_cache.clear()
    if path:                           # 失败不缓存，下次还可重试
        _exe_cache[pid] = path
    return path


def get_window_title(hwnd) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def get_pid(hwnd) -> int:
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def resolve_uwp_pid(hwnd, host_pid: int) -> int:
    """UWP 应用（计算器、设置等）的前台窗口属于 ApplicationFrameHost.exe，
    真正的应用进程在它的子窗口里，这里把它找出来。"""
    found = []

    def _cb(child, _lparam):
        child_pid = get_pid(child)
        if child_pid and child_pid != host_pid:
            found.append(child_pid)
            return False
        return True

    user32.EnumChildWindows(hwnd, WNDENUMPROC(_cb), 0)
    return found[0] if found else host_pid


def get_idle_seconds() -> float:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    # GetTickCount 是 32 位毫秒计数，约 49.7 天回绕一次，用掩码处理回绕
    return ((kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0


def take_snapshot(idle_threshold: float) -> Snapshot:
    try:
        idle = get_idle_seconds()
        if idle >= idle_threshold:
            return Snapshot("idle", "[空闲]", "", "", 0, idle_sec=idle)

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return Snapshot("no_window", "[无前台窗口]", "", "", 0)

        title = get_window_title(hwnd)
        pid = get_pid(hwnd)
        exe_path = get_exe_path(pid)
        if exe_path.lower().endswith("applicationframehost.exe"):
            real_pid = resolve_uwp_pid(hwnd, pid)
            if real_pid != pid:
                pid, exe_path = real_pid, get_exe_path(real_pid) or exe_path

        if exe_path:
            name = Path(exe_path).name
        elif pid:
            name = f"[未知进程:{pid}]"   # 通常是更高权限进程，拿不到路径
        else:
            name = "[未知进程]"
        if name.lower() in LOCK_PROCESSES:
            # 锁屏界面也是一个「前台窗口」，但人并不在：记成离开，不能当成在工作
            return Snapshot("no_window", LOCK_NAME, "", "", 0)
        if is_private(title):
            # 无痕窗口 / 命中敏感词：标题根本不落盘（原始标题、核心标题都换成占位），只留进程名和时长
            return Snapshot("active", name, exe_path, REDACTED, pid, REDACTED)
        return Snapshot("active", name, exe_path, title or "[无标题]", pid)
    except Exception as exc:  # noqa: BLE001  任何底层异常都兜底成「未知」
        return Snapshot("active", "[采集失败]", "", f"{type(exc).__name__}", 0)


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    REAL NOT NULL,          -- Unix 时间戳（秒）
    ended_at      REAL,                   -- 正常退出时写入；为空说明上次异常中断
    poll_interval REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS activities (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    start_ts      REAL NOT NULL,          -- 进入该窗口的时间
    end_ts        REAL NOT NULL,          -- 离开该窗口的时间（进行中时定期刷新）
    state         TEXT NOT NULL,          -- active / idle / no_window
    process_name  TEXT NOT NULL,
    exe_path      TEXT NOT NULL DEFAULT '',
    window_title  TEXT NOT NULL DEFAULT '',   -- 该段开始时的原始标题
    pid           INTEGER NOT NULL DEFAULT 0,
    title_key     TEXT NOT NULL DEFAULT ''    -- 清洗后的核心标题（v2 新增）
);

CREATE INDEX IF NOT EXISTS idx_activities_start ON activities(start_ts);
CREATE INDEX IF NOT EXISTS idx_activities_session ON activities(session_id);
"""

VIEW_SQL = """
DROP VIEW IF EXISTS v_timeline;
CREATE VIEW v_timeline AS
SELECT
    a.id,
    a.session_id,
    datetime(a.start_ts, 'unixepoch', 'localtime') AS start_time,
    datetime(a.end_ts,   'unixepoch', 'localtime') AS end_time,
    round(a.end_ts - a.start_ts, 1)                AS duration_sec,
    a.state,
    a.process_name,
    a.title_key                                    AS title,
    a.window_title                                 AS raw_title
FROM activities a
ORDER BY a.start_ts;
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """老数据库升级：v1 没有 title_key 列，补上并用清洗规则回填。"""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    cols = {row[1] for row in conn.execute("PRAGMA table_info(activities)")}
    if "title_key" not in cols:
        conn.execute("ALTER TABLE activities ADD COLUMN title_key TEXT NOT NULL DEFAULT ''")
    rows = conn.execute("SELECT id, window_title FROM activities WHERE title_key=''").fetchall()
    conn.executemany("UPDATE activities SET title_key=? WHERE id=?",
                     [(clean_title(t), i) for i, t in rows])
    conn.executescript(VIEW_SQL)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()


def open_db(path: Path | str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")      # 写入不阻塞读取，且减少磁盘同步
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# 记录器主循环
# ---------------------------------------------------------------------------
def _app(snap: Snapshot) -> tuple:
    return (snap.state, snap.process_name)


class Tracker:
    def __init__(self, conn: sqlite3.Connection, interval: float,
                 idle_threshold: float, verbose: bool,
                 snapshot_fn: Callable[[float], Snapshot] = None,
                 clock: Callable[[], float] = time.time,
                 on_return: Callable[[float], None] | None = None,
                 guardian=None):
        """snapshot_fn / clock 可替换，测试时用假数据和假时钟驱动。
        on_return(回归时刻)：离开够久后回到电脑前的那一刻调用（见 _fire_return）。
        guardian：L2–L4 分级提醒的判定器（levels.Guardian），每关闭一段喂给它，每分钟/每次切换问它一次。"""
        self.on_return = on_return
        self.guardian = guardian
        self._last_guard = float("-inf")
        self.conn = conn
        self.interval = interval
        self.idle_threshold = idle_threshold
        self.verbose = verbose
        self.snapshot_fn = snapshot_fn or take_snapshot
        self.clock = clock
        cur = conn.execute("INSERT INTO sessions(started_at, poll_interval) VALUES (?, ?)",
                           (clock(), interval))
        conn.commit()
        self.session_id = cur.lastrowid

        self.current: Snapshot | None = None
        self.current_row: int | None = None
        self.current_start = 0.0
        self.last_seen = 0.0
        self.last_flush = 0.0
        self.pending: Snapshot | None = None
        self.pending_since = 0.0
        self.pending_count = 0
        # 这一轮「离开」从什么时候开始。空闲 → 锁屏 → 空闲 → 睡眠……这些都不是「在工作」，
        # 要连起来算总离开时长；只要回到正常窗口就清空。
        self.away_since: float | None = None
        self.away_locked = False                       # 这一轮离开里有没有锁屏/睡眠
        self.away_from_key: tuple | None = None        # 离开前最后那个窗口
        self.last_active_key: tuple | None = None

    # -- 片段开/关 ----------------------------------------------------------
    def _open(self, snap: Snapshot, start: float) -> None:
        if snap.state == "active":
            self.away_since = None
            self.away_locked = False
            self.last_active_key = snap.key
        else:
            if self.away_since is None:
                self.away_since = start
                self.away_from_key = self.last_active_key   # 离开前最后那个窗口
                self.away_locked = False
            if snap.state == "no_window":
                self.away_locked = True                     # 锁屏 / 没有前台窗口：人确实走了
        cur = self.conn.execute(
            "INSERT INTO activities(session_id, start_ts, end_ts, state, process_name,"
            " exe_path, window_title, pid, title_key) VALUES (?,?,?,?,?,?,?,?,?)",
            (self.session_id, start, start, snap.state, snap.process_name,
             snap.exe_path, snap.window_title, snap.pid, snap.title_key))
        self.conn.commit()
        self.current, self.current_row = snap, cur.lastrowid
        self.current_start = self.last_seen = self.last_flush = start

    def _close(self, end: float) -> None:
        if self.current is None:
            return
        end = max(end, self.current_start)
        self.conn.execute("UPDATE activities SET end_ts=? WHERE id=?", (end, self.current_row))
        self.conn.commit()
        if self.verbose:
            print(f"  [{end - self.current_start:6.1f}s] {self.current.process_name} | "
                  f"{self.current.title_key}", flush=True)
        if self.guardian is not None:
            try:
                self.guardian.closed(self.current_start, end, self.current.state,
                                     self.current.process_name, self.current.title_key)
            except Exception as exc:  # noqa: BLE001  分级提醒出任何错都不影响记录
                print(f"[警告] 分级提醒出错，已跳过：{exc!r}", file=sys.stderr, flush=True)
        self.current = self.current_row = None

    # -- 每次轮询 -----------------------------------------------------------
    def tick(self) -> None:
        row = self.current_row
        self._tick()
        if self.guardian is None or self.current is None:
            return
        # 切换了窗口，或距上次检查满 60 秒：问一次分级提醒（内存计算，几毫秒）
        now = self.clock()
        if self.current_row == row and now - self._last_guard < GUARD_INTERVAL:
            return
        self._last_guard = now
        c = self.current
        try:
            self.guardian.check(now, (self.current_start, now, c.state, c.process_name, c.title_key))
        except Exception as exc:  # noqa: BLE001
            print(f"[警告] 分级提醒出错，已跳过：{exc!r}", file=sys.stderr, flush=True)

    def _tick(self) -> None:
        now = self.clock()
        snap = self.snapshot_fn(self.idle_threshold)

        if self.current is None:
            self._open(snap, now)
            return

        # 电脑睡眠/休眠后醒来：上一段只算到最后一次看到的时刻
        # 睡眠本身也算离开；醒来后通常先是锁屏，那就等解锁（回到正常窗口）时再算回归
        if now - self.last_seen > SUSPEND_GAP:
            if self.away_since is None:
                self.away_from_key = self.last_active_key
            away_start = self.away_since if self.away_since is not None else self.last_seen
            self._close(self.last_seen)
            if self.guardian is not None:
                # 睡眠这段数据库里没有记录。醒来时如果没经过锁屏（没设密码），分级提醒会以为人一直在，
                # 把睡前的事和睡眠时长一起算成「漂移」。补一段离开给它，只喂判定器，不写库。
                try:
                    self.guardian.closed(self.last_seen, now, "no_window", "[睡眠]", "")
                except Exception as exc:  # noqa: BLE001
                    print(f"[警告] 分级提醒出错，已跳过：{exc!r}", file=sys.stderr, flush=True)
            self.pending = None
            self.away_since = away_start
            self.away_locked = True                         # 睡过觉：人确实走了
            self._open(snap, now)
            if snap.state == "active" and now - away_start >= RETURN_MIN_AWAY:
                self._fire_return(now)
            return

        # last_seen = 最近一次正常轮询的时刻。未确认的切换期间，时间仍算在当前段里，
        # 所以每轮都要刷新；否则长时间滚动的标题会被误判成「电脑睡眠过」。
        self.last_seen = now

        if snap.key == self.current.key:
            self.pending = None
        else:
            # 防抖：新窗口要连续出现 N 次才确认切换。
            # 同一软件内只是标题变了 → 要求更久的稳定期；闪烁/滚动的标题永远凑不够次数，
            # 于是一直留在原来那一段里。
            # 跨软件切换只要求「软件」稳定（目标软件标题在滚动也能正常确认切换）。
            same_app = _app(snap) == _app(self.current)
            if self.pending is not None and (
                    self.pending.key == snap.key
                    or (not same_app and _app(self.pending) == _app(snap))):
                self.pending_count += 1
            else:
                self.pending, self.pending_since, self.pending_count = snap, now, 1
            needed = TITLE_DEBOUNCE_POLLS if same_app else DEBOUNCE_POLLS
            if self.pending_count >= needed:
                switch_at = self.pending_since
                if self.pending.state == "idle" and self.pending.idle_sec:
                    # 键鼠停了 5 分钟才判定为空闲，但人其实是 5 分钟前走的：空闲起点挪回最后一次操作的时刻，
                    # 那 5 分钟不再算在上一个窗口头上（否则 8 分钟的事会被记成 13 分钟的「深度工作」）
                    switch_at = max(self.current_start, self.pending_since - self.pending.idle_sec)
                # 看整轮离开有多久，而不是只看最后一小段（锁屏/空闲会交替出现，单段往往不满 5 分钟）
                was_away = (self.away_since is not None
                            and switch_at - self.away_since >= RETURN_MIN_AWAY
                            and not self._just_watching(switch_at))
                self._close(switch_at)
                self._open(self.pending, switch_at)
                self.last_seen = now   # _open 会把它重置为 switch_at，这里改回当前时刻
                self.pending = None
                if was_away and self.current.state == "active":
                    self._fire_return(switch_at)   # 已落库之后再通知，子进程读得到完整轨迹
                return

        if now - self.last_flush >= FLUSH_INTERVAL:
            self.conn.execute("UPDATE activities SET end_ts=? WHERE id=?",
                              (self.last_seen, self.current_row))
            self.conn.commit()
            self.last_flush = now

    def _just_watching(self, back_at: float) -> bool:
        """「只看不动手」不算离开：读长文档、看教程时手很久没碰键鼠，看起来像离开了，其实人一直在。
        判定：这一轮「离开」期间没锁屏、没睡眠，回来的还是离开前那件事，并且不到 30 分钟。
        「同一件事」= 同一个窗口，或同一个分心目标（B 站自动连播换了下一集，标题变了也算），
        和 insights.absorb_passive 的口径一致。超过 30 分钟（吃完饭回来、屏幕停在原处）照常算回归。"""
        if self.away_locked or self.pending is None or self.away_from_key is None:
            return False
        if back_at - self.away_since >= PASSIVE_MAX:
            return False
        if self.pending.key == self.away_from_key:
            return True
        was = distraction_target(self.away_from_key[1], self.away_from_key[2])
        return was is not None and was == distraction_target(self.pending.process_name, self.pending.title_key)

    def _fire_return(self, at: float) -> None:
        """回归事件：离开（空闲/锁屏/睡眠）够久后，第一次确认回到了活跃窗口。
        只调用回调，回调必须立刻返回（实际是起一个后台子进程）；回调出任何错都不影响记录。"""
        if self.on_return is None:
            return
        try:
            self.on_return(at)
        except Exception as exc:  # noqa: BLE001
            print(f"[警告] 回归提醒启动失败，已跳过：{exc!r}", file=sys.stderr, flush=True)

    def finish(self) -> None:
        try:
            self._close(self.clock())
        finally:
            self.conn.execute("UPDATE sessions SET ended_at=? WHERE id=?",
                              (self.clock(), self.session_id))
            self.conn.commit()

    def run(self, duration: float | None, maintenance: Callable[[], None] | None = None,
            maintenance_every: float = MAINTENANCE_INTERVAL,
            stop_check: Callable[[], bool] | None = None) -> None:
        """maintenance：低频维护任务（检查画像是否过期），启动时跑一次，之后每 maintenance_every 秒一次。
        stop_check：每轮问一次「是不是该停了」（tracker.py stop 发来的信号），是就正常收尾退出。"""
        deadline = time.monotonic() + duration if duration else None
        next_tick = time.monotonic()
        next_maint = next_tick
        while deadline is None or time.monotonic() < deadline:
            if stop_check is not None and stop_check():
                break
            if maintenance and time.monotonic() >= next_maint:
                next_maint = time.monotonic() + maintenance_every
                try:
                    maintenance()
                except Exception as exc:  # noqa: BLE001  维护任务出任何问题都不影响记录
                    print(f"[警告] 后台维护失败，已跳过：{exc!r}", file=sys.stderr, flush=True)
            try:
                self.tick()
            except sqlite3.Error as exc:
                # 数据库被占用等问题：跳过本轮，下一轮重试，不退出
                print(f"[警告] 数据库写入失败，已跳过：{exc}", file=sys.stderr, flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[警告] 未预期错误，已跳过：{exc!r}", file=sys.stderr, flush=True)
            # 按固定节拍睡眠，避免误差累积；落后太多则直接对齐到当前时刻
            next_tick += self.interval
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()


def enable_power_saving() -> None:
    """把自身进程设为最低优先级 + Windows EcoQoS（效率模式），失败也无所谓。"""
    try:
        proc = kernel32.GetCurrentProcess()
        kernel32.SetPriorityClass(proc, IDLE_PRIORITY_CLASS)
        state = PROCESS_POWER_THROTTLING_STATE(
            1, PROCESS_POWER_THROTTLING_EXECUTION_SPEED, PROCESS_POWER_THROTTLING_EXECUTION_SPEED)
        kernel32.SetProcessInformation(proc, ProcessPowerThrottling,
                                       ctypes.byref(state), ctypes.sizeof(state))
    except Exception:  # noqa: BLE001
        pass


_mutex = None  # 进程活着就一直持有，退出时系统自动释放


def acquire_single_instance() -> bool:
    """用 Windows 命名互斥量保证只运行一个记录器。拿不到 API 时放行（宁可重复也不罢工）。"""
    global _mutex
    try:
        kernel32.CreateMutexW.restype = wt.HANDLE
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        _mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return not (_mutex and ctypes.get_last_error() == ERROR_ALREADY_EXISTS)
    except Exception:  # noqa: BLE001
        return True


def make_habits_maintenance() -> Callable[[], None] | None:
    """画像模块是可选的：导入失败（文件被删、有 bug）也只是不维护画像，记录照常。"""
    try:
        import habits
    except Exception as exc:  # noqa: BLE001
        print(f"[提示] 长期画像模块不可用，跳过自动重建：{exc!r}", file=sys.stderr, flush=True)
        return None
    child = None

    def maintain() -> None:
        nonlocal child
        if child is not None and child.poll() is None:
            return                                    # 上一次重建还没跑完
        child = habits.spawn_background_build() or child
    return maintain


def spawn_assistant(at: float):
    """起一个后台子进程跑「assistant.py auto --at 回归时刻」，自己立刻返回。
    tracker 有控制台时，子进程共用这个控制台（提醒直接打印在这里，不新开窗口）；
    没有控制台时（开机自启的 pythonw），子进程也不带窗口。
    两种情况下，子进程都会发一条系统通知（右下角，不抢焦点），并写进 reminders.log。"""
    has_console = sys.stdout is not None and getattr(sys.stdout, "isatty", lambda: False)()
    flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS
    if not has_console:
        flags |= subprocess.CREATE_NO_WINDOW
    out = None if has_console else subprocess.DEVNULL
    return subprocess.Popen([sys.executable, str(Path(__file__).with_name("assistant.py")),
                             "auto", "--at", f"{at:.3f}"],
                            stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                            cwd=str(Path(__file__).parent), creationflags=flags)


class Notifier:
    """所有级别（L1 回归、L2–L4 分级提醒）共用的「打扰额度」：
    - 同一时间只有一个助理子进程在说话；
    - 两次真正出声之间至少隔 cooldown（15 分钟）。冷却只从「真的出声了」的那次算起：
      子进程退出码为 0 才算（见 assistant.EXIT_SPOKE），判断完没出声、或崩溃了，都不占额度；
    - L4 熔断可以让它整体静音一段时间（mute）。
    读退出码用非阻塞的 poll()，绝不等待子进程，主循环不会被卡住。"""

    def __init__(self, cooldown: float = RETURN_COOLDOWN,
                 clock: Callable[[], float] = time.monotonic,
                 quiet_fn: Callable[[], str | None] | None = None,
                 log_fn: Callable[[str], None] | None = None,
                 event_fn: Callable[[dict], object] | None = None):
        """quiet_fn：防社死护栏（quiet.quiet_reason），返回「现在不适合出声」的原因。
        被它拦下的那次不占冷却、也不算「已提醒过」：开完会、退出全屏后，该提醒的还会提醒。"""
        self.cooldown, self.clock = cooldown, clock
        self.quiet_fn, self.log_fn, self.event_fn = quiet_fn, log_fn, event_fn   # event_fn：提醒档案（工作台用）
        self._info: dict | None = None             # 正要发的这条提醒是什么（被防社死拦下时记进档案）
        self.child = None
        self.child_at: float | None = None
        self.spoke_at: float | None = None
        self.mute_until = 0.0
        self._quiet_logged: str | None = None

    def _reap(self) -> bool:
        """上一个子进程还在跑 → True。跑完了就记下它有没有出声。"""
        if self.child is None:
            return False
        code = getattr(self.child, "poll", lambda: 0)()
        if code is None:
            if self.clock() - self.child_at < CHILD_TIMEOUT:
                return True
            # 子进程卡住了（比如网络挂起）：不能让它永远占着「正在说话」，否则之后所有提醒都会哑火
            try:
                self.child.kill()
            except Exception:  # noqa: BLE001
                pass
            code = -1                                  # 当作没出声，不占冷却
        if code == 0:
            self.spoke_at = self.child_at
        self.child = None
        return False

    def blocked(self) -> bool:
        """现在不能出声：有助理在说话、在冷却期内、或被 L4 静音了。"""
        if self._reap():
            return True
        now = self.clock()
        if now < self.mute_until:
            return True
        if self.spoke_at is not None and now - self.spoke_at < self.cooldown:
            return True
        return self._quiet()

    def _quiet(self) -> bool:
        """防社死：只在前面的条件都放行、真要出声时才检查（几毫秒）。同一个原因只记一次日志。"""
        reason = None
        if self.quiet_fn is not None:
            try:
                reason = self.quiet_fn()
            except Exception:  # noqa: BLE001  检测出错当作可以出声
                reason = None
        if reason and reason != self._quiet_logged and self.log_fn is not None:
            try:
                self.log_fn(f"{datetime.now():%Y-%m-%d %H:%M} | 防社死 | 有一条提醒没发出去：{reason}")
            except Exception:  # noqa: BLE001
                pass
        if reason and reason != self._quiet_logged and self.event_fn is not None:
            info = self._info or {}
            level = info.get("level")
            try:
                self.event_fn({**info, "kind": "blocked", "title": "防社死拦下",
                               "message": f"有一条{'L' + str(level) + ' ' if level else ''}提醒没发出去",
                               "why": f"{reason}。等这个状态结束，该提醒的还会提醒"
                                      + ("（回归提醒除外）。" if level == 1 else "。")})
            except Exception:  # noqa: BLE001
                pass
        self._quiet_logged = reason
        return bool(reason)

    def spawn(self, start: Callable[[], object], info: dict | None = None) -> bool:
        """额度允许就起一个子进程（start() 必须立刻返回），返回是否起了。
        info：这条提醒的摘要（级别、断点），被防社死拦下时写进提醒档案。"""
        self._info = info
        if self.blocked():
            return False
        self.child_at = self.clock()
        self.child = start()
        return True

    def mute(self, seconds: float) -> None:
        self.mute_until = max(self.mute_until, self.clock() + seconds)

    def unmute(self) -> None:
        """工作台上的「取消静音」：L4 熔断的静音也一并解除（用户自己说了算）。"""
        self.mute_until = 0.0

    def status(self) -> dict:
        """给工作台看的实时状态（秒数都是「还剩多久」）。"""
        now = self.clock()
        cool = self.cooldown - (now - self.spoke_at) if self.spoke_at is not None else 0.0
        return {"mute_left": max(0.0, self.mute_until - now), "cooldown_left": max(0.0, cool),
                "speaking": self.child is not None}


def make_return_hook(spawn: Callable[[float], object] = spawn_assistant,
                     cooldown: float = RETURN_COOLDOWN,
                     clock: Callable[[], float] = time.monotonic,
                     notifier: Notifier | None = None) -> Callable[[float], None]:
    """L1 回归事件 → 后台起助理。冷却、静音、「上一个还没说完」都由 Notifier 统一管。"""
    notifier = notifier or Notifier(cooldown, clock)

    def on_return(at: float) -> None:
        notifier.spawn(lambda: spawn(at), {"level": 1})
    return on_return


def cmd_run(args) -> None:
    if not acquire_single_instance():
        print("记录器已经在运行了（可能是开机自启的那个），本次直接退出。", flush=True)
        return
    enable_power_saving()
    write_pid()
    stop_check = make_stop_check()
    conn = open_db()
    import levels as lv            # 函数内导入：levels 经 assistant 间接导入了本模块
    from quiet import quiet_reason
    levels = frozenset() if args.no_assistant else lv.enabled_levels()
    import journal
    notifier = Notifier(quiet_fn=quiet_reason, log_fn=append_reminder_log,   # 所有级别共用一份冷却/静音/防社死
                        event_fn=journal.record)
    tracker = Tracker(conn, args.interval, args.idle, args.verbose,
                      on_return=make_return_hook(notifier=notifier) if 1 in levels else None,
                      guardian=lv.make_guardian(levels, notifier))
    ui_server = None
    if not args.no_ui:
        try:
            import ui                  # 工作台：本机网页，守护线程，没人访问时 CPU 为 0
            ui_server = ui.start_background(notifier, levels)
        except Exception as exc:  # noqa: BLE001  工作台出任何问题都不影响记录
            print(f"[提示] 工作台没能启动，记录照常：{exc!r}", file=sys.stderr, flush=True)
    print(f"开始记录（会话 #{tracker.session_id}），数据库：{DB_PATH.name}"
          + (f"，{args.duration:g} 秒后自动停止" if args.duration else "，Ctrl+C 停止")
          + f"。提醒级别：{lv.describe_levels(levels)}", flush=True)
    cpu0, wall0 = time.process_time(), time.monotonic()
    try:
        tracker.run(args.duration, None if args.no_habits else make_habits_maintenance(),
                    stop_check=stop_check)
    except KeyboardInterrupt:
        pass
    finally:
        if ui_server is not None:
            import ui
            ui.stop_background(ui_server)
        tracker.finish()
        conn.close()
        remove_pid()
    cpu, wall = time.process_time() - cpu0, time.monotonic() - wall0
    print(f"记录结束：运行 {wall:.1f}s，消耗 CPU 时间 {cpu:.3f}s"
          f"（平均占用约 {cpu / wall * 100 if wall else 0:.3f}% 单核）", flush=True)


# ---------------------------------------------------------------------------
# 开机自启：写入当前用户的注册表 Run 项（不需要管理员权限，任务管理器「启动应用」里可见可禁用）
# ---------------------------------------------------------------------------
def autostart_command() -> str:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")             # pythonw = 没有控制台窗口的 Python
    return f'"{pyw if pyw.exists() else exe}" "{Path(__file__).resolve()}" run'


def cmd_ui(args) -> None:
    import ui
    ui.open_ui(demo=args.demo)


SHORTCUT_PATH = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Work Trail.lnk"
# WScript.Shell 保存快捷方式时会把中文等非 ASCII 字符变成「?」（项目放在中文文件夹、用户名是中文时快捷方式就打不开），
# 所以它只负责建出文件，目标、参数、工作目录、说明都用 Shell.Application 的 ShellLinkObject 写（它按 Unicode 保存），
# 最后读回来核对路径真的存在，不对就报错，不留一个坏掉的快捷方式。
SHORTCUT_PS = r"""
$ErrorActionPreference = 'Stop'
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:WT_LNK)
$s.TargetPath = "$env:SystemRoot\System32\cmd.exe"
$s.Save()
$dir = [System.IO.Path]::GetDirectoryName($env:WT_LNK)
$leaf = [System.IO.Path]::GetFileName($env:WT_LNK)
$link = (New-Object -ComObject Shell.Application).Namespace($dir).ParseName($leaf).GetLink
$link.Path = $env:WT_EXE
$link.Arguments = $env:WT_ARGS
$link.WorkingDirectory = $env:WT_DIR
$link.Description = $env:WT_DESC
$link.Save()
$check = (New-Object -ComObject Shell.Application).Namespace($dir).ParseName($leaf).GetLink
if (-not (Test-Path -LiteralPath $check.Path) -or -not (Test-Path -LiteralPath $check.WorkingDirectory)) {
    Remove-Item -LiteralPath $env:WT_LNK
    exit 3
}
"""


def make_shortcut(path: Path = SHORTCUT_PATH) -> bool:
    """开始菜单里放一个「Work Trail」：点它打开工作台（pythonw，不弹黑窗口）。失败只返回 False。"""
    import base64
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    env = {**os.environ, "WT_LNK": str(path), "WT_EXE": str(pyw if pyw.exists() else exe),
           "WT_ARGS": f'"{Path(__file__).resolve()}" ui', "WT_DIR": str(Path(__file__).resolve().parent),
           "WT_DESC": "Work Trail 工作台"}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                            "-EncodedCommand", base64.b64encode(SHORTCUT_PS.encode("utf-16-le")).decode("ascii")],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=env, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        return r.returncode == 0 and path.exists()
    except Exception:  # noqa: BLE001
        return False


def cmd_install(args) -> None:
    import winreg
    cmd = autostart_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
        winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
    print(f"已设置开机自启：下次登录后静默记录。\n  启动命令：{cmd}\n"
          "  想立刻开始：python tracker.py start（后台静默，不占终端；重复启动会自动跳过）。\n"
          "  取消：python tracker.py uninstall（或在任务管理器 →「启动应用」里禁用 WorkTrail）")
    if make_shortcut():
        print("已在开始菜单放了「Work Trail」：点它打开工作台（也可以运行 python tracker.py ui）。")
    else:
        print("开始菜单快捷方式没建成（不影响使用）：想看工作台就运行 python tracker.py ui。")


def cmd_uninstall(args) -> None:
    import winreg
    cmd_stop(args)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, AUTOSTART_NAME)
        print("已取消开机自启。数据（timeline.db、profile.json、reminders.log）都还在，想删可以手动删除。")
    except FileNotFoundError:
        print("本来就没有设置开机自启。")
    try:
        SHORTCUT_PATH.unlink()
        print("已删除开始菜单里的「Work Trail」。")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 后台生命周期：start / status / stop / doctor
# 开机自启跑的是没有窗口的 pythonw，普通用户看不见它；这几条命令让它「看得见、管得住」。
# ---------------------------------------------------------------------------
PID_PATH = Path(__file__).resolve().with_name("tracker.pid")      # 已被 .gitignore 忽略
STOP_EVENT_NAME = r"Local\WorkTrail.Stop"
REMINDER_LOG_PATH = Path(__file__).resolve().with_name("reminders.log")
STALE_AFTER = 60.0     # 记录器每 15 秒（FLUSH_INTERVAL）写一次库；超过 4 个周期没写才算「卡住了」
SYNCHRONIZE, EVENT_MODIFY_STATE, PROCESS_TERMINATE = 0x00100000, 0x0002, 0x0001
STILL_ACTIVE = 259
_stop_event = None


def append_reminder_log(line: str) -> None:
    try:
        with REMINDER_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def write_pid() -> None:
    try:
        PID_PATH.write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass


def remove_pid() -> None:
    try:
        if PID_PATH.read_text(encoding="ascii").strip() == str(os.getpid()):
            PID_PATH.unlink()
    except OSError:
        pass


def read_pid() -> int | None:
    try:
        return int(PID_PATH.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def make_stop_check() -> Callable[[], bool] | None:
    """建一个命名事件，tracker.py stop 把它点亮，主循环每轮看一眼（不等待，耗时可忽略）。"""
    global _stop_event
    try:
        kernel32.CreateEventW.restype = wt.HANDLE
        kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
        kernel32.ResetEvent.argtypes = [wt.HANDLE]
        kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        kernel32.WaitForSingleObject.restype = wt.DWORD
        _stop_event = kernel32.CreateEventW(None, True, False, STOP_EVENT_NAME)
        if not _stop_event:
            return None
        kernel32.ResetEvent(_stop_event)              # 上次 stop 留下的信号不算数
        return lambda: kernel32.WaitForSingleObject(_stop_event, 0) == 0
    except Exception:  # noqa: BLE001  拿不到就只是不能被优雅叫停，记录照常
        return None


def is_running() -> bool:
    """记录器在不在跑：看它的命名互斥量在不在（比看 PID 可靠，PID 可能被别的程序复用）。"""
    kernel32.OpenMutexW.restype = wt.HANDLE
    kernel32.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    h = kernel32.OpenMutexW(SYNCHRONIZE, False, MUTEX_NAME)
    if h:
        kernel32.CloseHandle(h)
        return True
    return False


def _wait(cond: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.2)
    return cond()


def last_write_age(db_path: Path = DB_PATH) -> float | None:
    if not Path(db_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute("SELECT MAX(end_ts) FROM activities").fetchone()
        finally:
            conn.close()
        return time.time() - row[0] if row and row[0] else None
    except sqlite3.Error:
        return None


def today_active_sec(db_path: Path = DB_PATH) -> float:
    if not Path(db_path).exists():
        return 0.0
    from insights import load_segments              # 函数内导入：insights 导入了本模块
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    conn = open_db(db_path)
    try:
        return sum(min(s.end, time.time()) - max(s.start, start)
                   for s in load_segments(conn, start) if s.state == "active")
    finally:
        conn.close()


def autostart_installed() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            winreg.QueryValueEx(key, AUTOSTART_NAME)
        return True
    except OSError:
        return False


def profile_state() -> str:
    try:
        import json
        p = json.loads(Path(__file__).resolve().with_name("profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "还没有生成（tracker 运行后每小时检查一次，攒够 3 个有效工作日后生成）"
    days = (p.get("window") or {}).get("valid_days", 0)
    if p.get("status") == "ready":
        return f"已生效（{days} 个有效工作日，置信度 {(p.get('window') or {}).get('confidence', '?')}）"
    return (f"冷启动中：已有 {days} 个有效工作日（当天专注 ≥1 小时），还差 {max(0, 3 - days)} 天。"
            "期间 L1、L2、L4 正常工作，L3 心流护卫等画像生效后自动开启")


def print_status() -> bool:
    """打印运行状态，返回「是否在正常记录」。"""
    from levels import describe_levels, enabled_levels
    running = is_running()
    age = last_write_age()
    healthy = running and age is not None and age <= STALE_AFTER
    if running:
        pid = read_pid()
        print(f"  记录器      ：运行中" + (f"（PID {pid}）" if pid else ""))
        if age is None:
            print("  最后写入    ：数据库里还没有记录")
        elif age <= STALE_AFTER:
            print(f"  最后写入    ：{age:.0f} 秒前（正常，每 15 秒写一次）")
        else:
            print(f"  最后写入    ：{age / 60:.0f} 分钟前  ← 异常：进程在，但没在写。可以 stop 再 start 试试")
    else:
        print("  记录器      ：没有运行  ← 运行 python tracker.py start 在后台启动")
    print(f"  今日已记录  ：{today_active_sec() / 3600:.1f} 小时（活跃窗口）")
    print(f"  开机自启    ：{'已开启' if autostart_installed() else '未开启（python tracker.py install）'}")
    print(f"  提醒级别    ：{describe_levels(enabled_levels())}（.env 的 WORKTRAIL_LEVELS 可改）")
    print(f"  长期画像    ：{profile_state()}")
    return healthy


def cmd_status(args) -> None:
    print("===== Work Trail 状态 =====")
    print_status()


def cmd_start(args) -> None:
    if is_running():
        print("记录器已经在后台运行了。")
        print_status()
        return
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen([str(pyw if pyw.exists() else exe), str(Path(__file__).resolve()), "run"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     cwd=str(Path(__file__).resolve().parent), creationflags=flags, close_fds=True)
    if _wait(is_running, 8):
        print("已在后台静默启动（没有窗口）。关掉这个终端也不影响它。")
        time.sleep(1.5)
        print_status()
    else:
        print("启动失败：8 秒内没检测到记录器。可以先前台运行 python tracker.py run 看看报错。")


def cmd_stop(args) -> None:
    if not is_running():
        print("记录器没有在运行。")
        return
    kernel32.OpenEventW.restype = wt.HANDLE
    kernel32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    kernel32.SetEvent.argtypes = [wt.HANDLE]
    h = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, STOP_EVENT_NAME)
    if h:
        kernel32.SetEvent(h)
        kernel32.CloseHandle(h)
        if _wait(lambda: not is_running(), 5):
            print("记录器已停止（最后一段已写完整）。想再开：python tracker.py start")
            return
    # 优雅退出没成功（例如老版本记录器没有停止信号）：按 PID 强制结束，先确认它确实是 Python
    pid = read_pid()
    handle = kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid) if pid else None
    if handle:
        try:
            if Path(get_exe_path(pid)).name.lower().startswith("python"):
                kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
                kernel32.TerminateProcess(handle, 0)
        finally:
            kernel32.CloseHandle(handle)
    if _wait(lambda: not is_running(), 3):
        print("记录器已停止（强制结束）。想再开：python tracker.py start")
    else:
        print("没能停止记录器：请在任务管理器里结束 pythonw.exe。")


def cmd_doctor(args) -> None:
    """新用户的一键自检：在不在跑、大模型通不通、通知能不能弹、现在会不会被防社死拦下。"""
    from assistant import notify_toast
    from llm import LLMUnavailable, chat_json, load_env
    from quiet import quiet_reason
    load_env()
    print("===== Work Trail 自检 =====")
    healthy = print_status()

    if not os.environ.get("DEEPSEEK_API_KEY"):
        print("  DeepSeek    ：未配置 Key —— 没关系，提醒会用本地模板，任何内容都不会上传")
    else:
        t = time.perf_counter()
        try:
            chat_json('只输出 json：{"ok": true}', "ping", max_tokens=10)
            print(f"  DeepSeek    ：连通，耗时 {(time.perf_counter() - t) * 1000:.0f} 毫秒")
        except LLMUnavailable as exc:
            print(f"  DeepSeek    ：不通（{exc}）—— 提醒会自动退回本地模板，不影响使用")

    reason = quiet_reason()
    print(f"  防社死护栏  ：{'此刻会拦下提醒：' + reason if reason else '此刻可以正常提醒'}")
    try:
        import ui
        url = ui.running_url()
    except Exception:  # noqa: BLE001
        url = None
    if url:
        print("  工作台      ：正常（python tracker.py ui 打开；通知上的「查看上下文」也能直达）")
    elif is_running():
        print("  工作台      ：记录器在跑，但工作台没开（可能是旧版本：stop 再 start 即可）")
    else:
        print("  工作台      ：记录器没跑，python tracker.py ui 会临时打开一个只读的")
    print(f"  开始菜单    ：{'已有「Work Trail」' if SHORTCUT_PATH.exists() else '没有（python tracker.py install 会创建）'}")
    if getattr(args, "no_toast", False):
        return
    ok = notify_toast("Work Trail 部署成功", "这是一条静音测试通知。以后的提醒都会这样出现在右下角，几秒后自动收起。")
    if ok:
        print("  测试通知    ：已发出 → 请看屏幕右下角。"
              "如果没看到，请检查「设置 → 系统 → 通知」是否允许 Windows PowerShell 发通知、是否开着勿扰")
    else:
        print("  测试通知    ：发送失败（PowerShell 被禁用或系统通知不可用）—— 提醒仍会写进 reminders.log")
    if not healthy:
        print("\n提示：记录器现在没在正常记录，提醒不会出现。运行 python tracker.py start 启动它。")


# ---------------------------------------------------------------------------
# 时间线打印
# ---------------------------------------------------------------------------
def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _fit(s: str, width: int) -> str:
    """按终端显示宽度截断/补齐（中文占 2 格）。"""
    out, w = "", 0
    for c in s:
        cw = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if w + cw > width - (1 if _width(s) > width else 0):
            out += "…"
            w += 1
            break
        out, w = out + c, w + cw
    return out + " " * max(0, width - w)


def cmd_show(args) -> None:
    if not DB_PATH.exists():
        print("还没有数据库，请先运行：python tracker.py run")
        return
    conn = open_db()
    cols = "id, session_id, start_time, end_time, duration_sec, state, process_name, title"
    if args.all:
        rows = conn.execute(f"SELECT {cols} FROM v_timeline").fetchall()
        header = "全部时间线"
    else:
        sid = args.session or conn.execute("SELECT max(id) FROM sessions").fetchone()[0]
        rows = conn.execute(f"SELECT {cols} FROM v_timeline WHERE session_id=?",
                            (sid,)).fetchall()
        header = f"会话 #{sid} 时间线"
    conn.close()

    print(f"\n===== {header}（共 {len(rows)} 段）=====")
    print(_fit("开始", 9) + _fit("结束", 9) + _fit("时长(s)", 9) + _fit("进程", 22) + "窗口标题")
    print("-" * 100)
    totals: dict[str, float] = {}
    for _id, _sid, start, end, dur, _state, proc, title in rows:
        print(_fit(start[11:], 9) + _fit(end[11:], 9) + _fit(f"{dur:.1f}", 9)
              + _fit(proc, 22) + _fit(title, 60).rstrip())
        totals[proc] = totals.get(proc, 0.0) + dur

    if totals:
        print("\n----- 按进程汇总 -----")
        for proc, dur in sorted(totals.items(), key=lambda kv: -kv[1]):
            print(_fit(proc, 26) + f"{dur:7.1f}s")


def main() -> None:
    # Windows 控制台可能是 GBK，遇到 emoji 等字符时替换掉，避免打印崩溃
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="Windows 工作轨迹记录器（PoC）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="开始记录")
    p_run.add_argument("--duration", type=float, default=None, help="运行多少秒后自动停止")
    p_run.add_argument("--interval", type=float, default=POLL_INTERVAL, help="轮询间隔（秒）")
    p_run.add_argument("--idle", type=float, default=IDLE_THRESHOLD, help="空闲判定阈值（秒）")
    p_run.add_argument("-v", "--verbose", action="store_true", help="每次切换窗口时打印")
    p_run.add_argument("--no-habits", action="store_true", help="不自动维护长期画像")
    p_run.add_argument("--no-assistant", action="store_true",
                       help="关闭所有自动提醒（L1–L4），只记录；按级别开关用 .env 的 WORKTRAIL_LEVELS")
    p_run.add_argument("--no-ui", action="store_true", help="不启动工作台（本机网页）")
    p_run.set_defaults(func=cmd_run)
    p_ui = sub.add_parser("ui", help="打开工作台：看刚才的提醒、断点、往期提醒、一键静音")
    p_ui.add_argument("--demo", action="store_true", help="用虚构数据看完整效果（也用来截图）")
    p_ui.set_defaults(func=cmd_ui)

    p_inst = sub.add_parser("install", help="开机自启（静默，无窗口）")
    p_inst.set_defaults(func=cmd_install)
    p_uninst = sub.add_parser("uninstall", help="停止后台记录器并取消开机自启")
    p_uninst.set_defaults(func=cmd_uninstall)
    sub.add_parser("start", help="在后台静默启动记录器（不占终端）").set_defaults(func=cmd_start)
    sub.add_parser("stop", help="停止后台记录器（正常收尾）").set_defaults(func=cmd_stop)
    sub.add_parser("status", help="看记录器在不在跑、最后写入、今日时长、级别、画像").set_defaults(func=cmd_status)
    p_doc = sub.add_parser("doctor", help="一键自检：状态 + DeepSeek 连通 + 防社死 + 试弹一条通知")
    p_doc.add_argument("--no-toast", action="store_true", help="不发测试通知")
    p_doc.set_defaults(func=cmd_doctor)

    p_show = sub.add_parser("show", help="打印时间线")
    p_show.add_argument("--session", type=int, default=None, help="指定会话编号")
    p_show.add_argument("--all", action="store_true", help="打印全部会话")
    p_show.set_defaults(func=cmd_show)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
