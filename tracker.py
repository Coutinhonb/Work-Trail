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

from title_rules import clean_title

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
RETURN_MIN_AWAY = 300.0   # 空闲/锁屏段至少 5 分钟（加上 5 分钟的空闲判定 ≈ 离开 10 分钟）才算「回归」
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
        if get_idle_seconds() >= idle_threshold:
            return Snapshot("idle", "[空闲]", "", "", 0)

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

    # -- 片段开/关 ----------------------------------------------------------
    def _open(self, snap: Snapshot, start: float) -> None:
        if snap.state == "active":
            self.away_since = None
        elif self.away_since is None:
            self.away_since = start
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
            away_start = self.away_since if self.away_since is not None else self.last_seen
            self._close(self.last_seen)
            self.pending = None
            self.away_since = away_start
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
                # 看整轮离开有多久，而不是只看最后一小段（锁屏/空闲会交替出现，单段往往不满 5 分钟）
                was_away = (self.away_since is not None
                            and switch_at - self.away_since >= RETURN_MIN_AWAY)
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
            maintenance_every: float = MAINTENANCE_INTERVAL) -> None:
        """maintenance：低频维护任务（检查画像是否过期），启动时跑一次，之后每 maintenance_every 秒一次。"""
        deadline = time.monotonic() + duration if duration else None
        next_tick = time.monotonic()
        next_maint = next_tick
        while deadline is None or time.monotonic() < deadline:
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
                 clock: Callable[[], float] = time.monotonic):
        self.cooldown, self.clock = cooldown, clock
        self.child = None
        self.child_at: float | None = None
        self.spoke_at: float | None = None
        self.mute_until = 0.0

    def _reap(self) -> bool:
        """上一个子进程还在跑 → True。跑完了就记下它有没有出声。"""
        if self.child is None:
            return False
        code = getattr(self.child, "poll", lambda: 0)()
        if code is None:
            return True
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
        return self.spoke_at is not None and now - self.spoke_at < self.cooldown

    def spawn(self, start: Callable[[], object]) -> bool:
        """额度允许就起一个子进程（start() 必须立刻返回），返回是否起了。"""
        if self.blocked():
            return False
        self.child_at = self.clock()
        self.child = start()
        return True

    def mute(self, seconds: float) -> None:
        self.mute_until = max(self.mute_until, self.clock() + seconds)


def make_return_hook(spawn: Callable[[float], object] = spawn_assistant,
                     cooldown: float = RETURN_COOLDOWN,
                     clock: Callable[[], float] = time.monotonic,
                     notifier: Notifier | None = None) -> Callable[[float], None]:
    """L1 回归事件 → 后台起助理。冷却、静音、「上一个还没说完」都由 Notifier 统一管。"""
    notifier = notifier or Notifier(cooldown, clock)

    def on_return(at: float) -> None:
        notifier.spawn(lambda: spawn(at))
    return on_return


def cmd_run(args) -> None:
    if not acquire_single_instance():
        print("记录器已经在运行了（可能是开机自启的那个），本次直接退出。", flush=True)
        return
    enable_power_saving()
    conn = open_db()
    import levels as lv            # 函数内导入：levels 经 assistant 间接导入了本模块
    levels = frozenset() if args.no_assistant else lv.enabled_levels()
    notifier = Notifier()          # 所有级别共用一份冷却/静音
    tracker = Tracker(conn, args.interval, args.idle, args.verbose,
                      on_return=make_return_hook(notifier=notifier) if 1 in levels else None,
                      guardian=lv.make_guardian(levels, notifier))
    print(f"开始记录（会话 #{tracker.session_id}），数据库：{DB_PATH.name}"
          + (f"，{args.duration:g} 秒后自动停止" if args.duration else "，Ctrl+C 停止")
          + f"。提醒级别：{lv.describe_levels(levels)}", flush=True)
    cpu0, wall0 = time.process_time(), time.monotonic()
    try:
        tracker.run(args.duration, None if args.no_habits else make_habits_maintenance())
    except KeyboardInterrupt:
        pass
    finally:
        tracker.finish()
        conn.close()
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


def cmd_install(args) -> None:
    import winreg
    cmd = autostart_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
        winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
    print(f"已设置开机自启：下次登录后静默记录。\n  启动命令：{cmd}\n"
          "  想立刻开始，可以直接运行一次 python tracker.py run（重复启动会自动退出）。\n"
          "  取消：python tracker.py uninstall（或在任务管理器 →「启动应用」里禁用 WorkTrail）")


def cmd_uninstall(args) -> None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, AUTOSTART_NAME)
        print("已取消开机自启。正在后台运行的那个记录器不受影响，可在任务管理器里结束 pythonw.exe。")
    except FileNotFoundError:
        print("本来就没有设置开机自启。")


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
    p_run.set_defaults(func=cmd_run)

    p_inst = sub.add_parser("install", help="开机自启（静默，无窗口）")
    p_inst.set_defaults(func=cmd_install)
    p_uninst = sub.add_parser("uninstall", help="取消开机自启")
    p_uninst.set_defaults(func=cmd_uninstall)

    p_show = sub.add_parser("show", help="打印时间线")
    p_show.add_argument("--session", type=int, default=None, help="指定会话编号")
    p_show.add_argument("--all", action="store_true", help="打印全部会话")
    p_show.set_defaults(func=cmd_show)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
