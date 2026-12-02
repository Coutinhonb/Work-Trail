"""Phase 5：回到电脑前自动调起助理。全部为虚构数据、假时钟，数据库放在临时目录，不联网。"""
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import assistant  # noqa: E402
import tracker  # noqa: E402
from tracker import Snapshot, Tracker, make_return_hook, open_db  # noqa: E402

T0 = datetime(2026, 11, 30, 9, 30).timestamp()      # 周一 09:30
CODE = Snapshot("active", "Code.exe", "C:\\fake\\Code.exe",
                "insights.py - demo-proj - Visual Studio Code", 1)
WX = Snapshot("active", "Weixin.exe", "C:\\fake\\Weixin.exe", "项目群", 2)
IDLE = Snapshot("idle", "[空闲]", "", "", 0)


class FakeClock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def drive(conn, script, on_return, start=T0):
    """script = [(秒数, 快照), ...]，每秒 tick 一次；返回 tracker。"""
    clock = FakeClock(start)
    snaps = iter([s for sec, s in script for _ in range(sec)])
    holder = {"snap": None}

    def snapshot_fn(_idle):
        return holder["snap"]
    t = Tracker(conn, 1.0, 300, False, snapshot_fn=snapshot_fn, clock=clock, on_return=on_return)
    for snap in snaps:
        holder["snap"] = snap
        t.tick()
        clock.t += 1
    return t, clock


class TrackerReturnHookTest(unittest.TestCase):
    def test_long_idle_then_active_fires_once(self):
        calls = []
        drive(open_db(":memory:"), [(60, CODE), (600, IDLE), (30, WX)], calls.append)
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(calls[0], T0 + 660)          # 回到键盘的那一秒（防抖前的第一次）

    def test_reading_without_touching_is_not_away(self):
        """方案 A：读文档 20 分钟没碰键鼠，没锁屏，回来还是这个窗口 → 人一直在，不提醒。"""
        calls = []
        drive(open_db(":memory:"), [(900, CODE), (1200, IDLE), (30, CODE)], calls.append)
        self.assertEqual(calls, [])

    def test_same_window_after_30_minutes_still_reminds(self):
        """吃完饭回来，屏幕停在原处（没锁屏）：超过 30 分钟照常提醒。"""
        calls = []
        drive(open_db(":memory:"), [(900, CODE), (1900, IDLE), (30, CODE)], calls.append)
        self.assertEqual(len(calls), 1)

    def test_same_window_after_lock_still_reminds(self):
        """锁过屏 = 人确实走了：就算回来还是原窗口、只走了 12 分钟，也提醒。"""
        calls = []
        lock = Snapshot("no_window", tracker.LOCK_NAME, "", "", 0)
        drive(open_db(":memory:"), [(900, CODE), (60, IDLE), (660, lock), (30, CODE)], calls.append)
        self.assertEqual(len(calls), 1)

    def test_short_idle_stays_silent(self):
        calls = []
        drive(open_db(":memory:"), [(60, CODE), (200, IDLE), (30, CODE)], calls.append)
        self.assertEqual(calls, [])

    def test_switching_between_apps_is_not_a_return(self):
        calls = []
        drive(open_db(":memory:"), [(600, CODE), (600, WX), (60, CODE)], calls.append)
        self.assertEqual(calls, [])

    def test_wake_from_sleep_fires(self):
        calls = []
        t, clock = drive(open_db(":memory:"), [(60, CODE)], calls.append)
        clock.t += 3600                                    # 合上盖子睡了一小时
        t.snapshot_fn = lambda _i: CODE
        t.tick()
        self.assertEqual(calls, [clock.t])

    def test_idle_and_lock_screen_alternating_counts_as_one_absence(self):
        """真实电脑上的样子：空闲半分钟 → 锁屏 4 分钟 → 空闲半分钟 → 锁屏 4 分钟 → 解锁。
        每一小段都不满 5 分钟，但整轮离开早就够了，解锁那一刻要提醒。"""
        calls = []
        lock = Snapshot("no_window", tracker.LOCK_NAME, "", "", 0)
        idle = Snapshot("idle", "[空闲]", "", "", 0, idle_sec=300)    # 真实情况：判定空闲时已经停了 5 分钟
        drive(open_db(":memory:"),
              [(900, CODE), (30, idle), (240, lock), (30, idle), (240, lock), (30, CODE)], calls.append)
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(calls[0], T0 + 900 + 540)

    def test_idle_start_is_backdated_to_last_input(self):
        """键鼠停了 5 分钟才判定为空闲：那 5 分钟要还给「离开」，不能算在 VS Code 头上。"""
        idle = Snapshot("idle", "[空闲]", "", "", 0, idle_sec=300)
        t, _ = drive(open_db(":memory:"), [(900, CODE), (60, idle), (5, CODE)], lambda at: None)
        rows = t.conn.execute("SELECT state, start_ts, end_ts FROM activities ORDER BY id").fetchall()
        self.assertEqual(rows[0][0], "active")
        self.assertAlmostEqual(rows[0][2] - rows[0][1], 600)     # 900 秒里最后 300 秒其实人已经走了
        self.assertEqual(rows[1][0], "idle")
        self.assertAlmostEqual(rows[1][1], T0 + 600)

    def test_wake_into_lock_screen_fires_on_unlock(self):
        """合盖睡一小时 → 醒来先是锁屏 → 1 分钟后解锁：在解锁那一刻提醒，而不是醒来那一刻。"""
        calls = []
        lock = Snapshot("no_window", tracker.LOCK_NAME, "", "", 0)
        t, clock = drive(open_db(":memory:"), [(60, CODE)], calls.append)
        clock.t += 3600
        for snap in [lock] * 60 + [CODE] * 5:
            t.snapshot_fn = lambda _i, s=snap: s
            t.tick()
            clock.t += 1
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(calls[0], T0 + 60 + 3600 + 60)

    def test_brief_lock_is_not_a_return(self):
        calls = []
        lock = Snapshot("no_window", tracker.LOCK_NAME, "", "", 0)
        drive(open_db(":memory:"), [(900, CODE), (120, lock), (30, CODE)], calls.append)
        self.assertEqual(calls, [])

    def test_old_lockapp_rows_are_read_as_away(self):
        """旧数据里锁屏被记成「在用 LockApp.exe」，读库时要还原成离开。"""
        from insights import load_segments
        conn = open_db(":memory:")
        conn.execute("INSERT INTO sessions(started_at, poll_interval) VALUES (?, 1)", (T0,))
        conn.execute("INSERT INTO activities(session_id, start_ts, end_ts, state, process_name,"
                     " exe_path, window_title, pid, title_key) VALUES (1,?,?,?,?,?,?,?,?)",
                     (T0, T0 + 300, "active", "LockApp.exe", "C:\\fake\\LockApp.exe", "Windows 默认锁屏界面", 9,
                      "Windows 默认锁屏界面"))
        s = load_segments(conn, T0 - 1)[0]
        self.assertEqual((s.state, s.process, s.title), ("no_window", tracker.LOCK_NAME, ""))

    def test_hook_errors_never_break_recording(self):
        def boom(_at):
            raise RuntimeError("助理坏了")
        with mock.patch("sys.stderr"):
            t, _ = drive(open_db(":memory:"), [(60, CODE), (600, IDLE), (30, WX)], boom)
        states = [r[0] for r in t.conn.execute("SELECT state FROM activities ORDER BY id")]
        self.assertEqual(states, ["active", "idle", "active"])


class CooldownTest(unittest.TestCase):
    def test_cooldown_and_running_child(self):
        clock = FakeClock(0.0)
        spawned = []

        class Child:
            running = True

            def poll(self):
                return None if self.running else 0

        def spawn(at):
            spawned.append(at)
            return Child()
        hook = make_return_hook(spawn, cooldown=900, clock=clock)
        hook(1.0)
        clock.t = 100
        hook(2.0)                                          # 上一个助理还在说话 → 不再起新的
        self.assertEqual(spawned, [1.0])
        Child.running = False
        clock.t = 2500
        hook(3.0)
        clock.t = 2600
        hook(4.0)                                          # 距上次 100 秒，冷却中
        self.assertEqual(spawned, [1.0, 3.0])

    def test_spawn_is_background_and_silent(self):
        with mock.patch.object(tracker.subprocess, "Popen") as fake, \
                mock.patch.object(tracker.sys, "stdout", None):
            tracker.spawn_assistant(123.0)
        args, kwargs = fake.call_args
        self.assertEqual(args[0][-3:], ["auto", "--at", "123.000"])
        self.assertEqual(kwargs["stdin"], tracker.subprocess.DEVNULL)
        self.assertTrue(kwargs["creationflags"] & tracker.subprocess.CREATE_NO_WINDOW)


class AutoRemindTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.db, self.profile, self.log = d / "t.db", d / "profile.json", d / "reminders.log"
        self.profile.write_text(json.dumps({
            "status": "ready", "built_at": datetime.fromtimestamp(T0).isoformat(),
            "tags": {"golden_hours": {"evidence": {"start": "09:30", "end": "11:30"}},
                     "interrupters": {"evidence": [{"app": "微信", "immunity": "低", "fail_rate": 0.5}]}}},
            ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _remind(self, at):
        with mock.patch("builtins.print"):
            return assistant.auto_remind(at, offline=True, db_path=self.db,
                                         profile_path=self.profile, log_path=self.log)

    def test_end_to_end_tracker_triggers_guarded_reminder(self):
        """真实 Tracker 写临时库 → 回归钩子 → auto_remind 读库 + 画像 → 护卫提醒写进日志。
        回来时前台仍是原来的 VS Code 窗口，也要提醒（只看回归时刻之前的轨迹）。"""
        results = []
        conn = open_db(self.db)
        drive(conn, [(1500, CODE), (40, WX), (900, CODE), (180, WX), (1200, IDLE), (20, CODE)],
              lambda at: results.append(self._remind(at)))
        conn.close()
        self.assertEqual(len(results), 1)
        self.assertIn("微信先放放", results[0])
        self.assertIn("insights.py", results[0])
        log = self.log.read_text(encoding="utf-8")
        self.assertIn("护卫（黄金时段、微信）", log)

    def test_nothing_worth_reminding_is_fully_silent(self):
        conn = open_db(self.db)
        _, clock = drive(conn, [(120, CODE), (900, IDLE)], None)
        conn.close()
        self.assertIsNone(self._remind(clock.t))
        self.assertFalse(self.log.exists())

    def test_wake_from_sleep_without_idle_segment(self):
        conn = open_db(self.db)
        _, clock = drive(conn, [(1800, CODE)], None)
        conn.close()
        msg = self._remind(clock.t + 3600)                  # 睡眠期间没有任何片段
        self.assertIsNotNone(msg)
        self.assertIn("insights.py", msg)

    def test_notification_is_sent_with_guard_title(self):
        conn = open_db(self.db)
        _, clock = drive(conn, [(1500, CODE), (40, WX), (900, CODE), (180, WX), (1200, IDLE)], None)
        conn.close()
        with mock.patch.object(assistant, "notify_toast", return_value=True) as toast, \
                mock.patch("builtins.print"):
            msg = assistant.auto_remind(clock.t, offline=True, db_path=self.db,
                                        profile_path=self.profile, log_path=self.log, notify=True)
        title, body = toast.call_args[0]
        self.assertIn("护卫模式（黄金时段、微信）", title)
        self.assertEqual(body, msg)

    def test_no_notification_when_silent(self):
        conn = open_db(self.db)
        _, clock = drive(conn, [(120, CODE), (900, IDLE)], None)
        conn.close()
        with mock.patch.object(assistant, "notify_toast") as toast:
            self._remind(clock.t)
        toast.assert_not_called()

    def test_log_is_capped(self):
        self.log.write_text("旧记录\n" * 60000, encoding="utf-8")
        assistant.append_log("新记录", self.log)
        self.assertLess(self.log.stat().st_size, assistant.LOG_MAX_BYTES)
        self.assertTrue(self.log.read_text(encoding="utf-8").endswith("新记录\n"))


class ToastTest(unittest.TestCase):
    """系统通知：不带窗口、不等操作、文字走环境变量（不拼进脚本），失败只返回 False。"""

    def test_toast_call_is_hidden_and_text_is_not_code(self):
        tricky = "'; Remove-Item C:\\ -WhatIf; '<b>"
        with mock.patch.object(assistant.subprocess, "run") as run, \
                mock.patch.object(assistant.os, "name", "nt"):
            run.return_value.returncode = 0
            self.assertTrue(assistant.notify_toast("标题", tricky))
        args, kwargs = run.call_args
        self.assertIn("-NonInteractive", args[0])
        self.assertTrue(kwargs["creationflags"] & assistant.subprocess.CREATE_NO_WINDOW)
        self.assertEqual(kwargs["stdin"], assistant.subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["WT_TOAST_BODY"], tricky)
        self.assertNotIn("Remove-Item", " ".join(args[0]))
        self.assertIn("silent=\"true\"", assistant.TOAST_PS)       # 静音

    def test_toast_failures_never_raise(self):
        for err in (FileNotFoundError("没有 powershell"),
                    assistant.subprocess.TimeoutExpired("powershell", 15)):
            with self.subTest(err), mock.patch.object(assistant.subprocess, "run", side_effect=err), \
                    mock.patch.object(assistant.os, "name", "nt"):
                self.assertFalse(assistant.notify_toast("t", "b"))


if __name__ == "__main__":
    unittest.main()
