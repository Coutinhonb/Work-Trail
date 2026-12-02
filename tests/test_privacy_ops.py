"""2026-12-03 开源前完善：防社死护栏、隐私脱敏、后台启停、分心名单。全部为虚构数据，不联网、不发通知。
注意：不在测试里触发「停止信号」，免得把正在后台运行的真实记录器停掉。"""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import quiet  # noqa: E402
import title_rules  # noqa: E402
import tracker  # noqa: E402
from assistant import _block_info  # noqa: E402
from distractions import target  # noqa: E402
from insights import FocusBlock, load_segments  # noqa: E402
from levels import Guardian  # noqa: E402
from title_rules import REDACTED, is_private  # noqa: E402
from tracker import Notifier, Snapshot, Tracker, open_db  # noqa: E402

T0 = 1_796_000_000.0


class RedactTest(unittest.TestCase):
    def test_private_windows(self):
        self.assertTrue(is_private("新建标签页 - [InPrivate] - Microsoft Edge", extra=()))
        self.assertTrue(is_private("某页 — Mozilla Firefox Private Browsing", extra=()))
        self.assertTrue(is_private("某页 - 无痕模式", extra=()))
        self.assertFalse(is_private("insights.py - demo-proj - Visual Studio Code", extra=()))

    def test_custom_keywords(self):
        self.assertTrue(is_private("某某银行 - 个人网银 - Microsoft Edge", extra=("银行",)))
        self.assertTrue(is_private("PROJECT-ZEUS 周报.docx", extra=("project-zeus",)))   # 不区分大小写

    def test_keywords_from_env(self):
        with mock.patch.dict("os.environ", {"WORKTRAIL_REDACT_KEYWORDS": "密码， 保密代号"}), \
                mock.patch.object(title_rules, "_user_keywords", None):
            self.assertEqual(title_rules.redact_keywords(), ("密码", "保密代号"))

    def test_old_rows_are_masked_when_read(self):
        conn = open_db(":memory:")
        conn.execute("INSERT INTO sessions(started_at, poll_interval) VALUES (?, 1)", (T0,))
        conn.execute("INSERT INTO activities(session_id, start_ts, end_ts, state, process_name, exe_path,"
                     " window_title, pid, title_key) VALUES (1,?,?,?,?,?,?,?,?)",
                     (T0, T0 + 600, "active", "msedge.exe", "", "某页 - [InPrivate] - Microsoft Edge", 1,
                      "某页 - [InPrivate] - Microsoft Edge"))
        self.assertEqual(load_segments(conn, T0 - 1)[0].title, REDACTED)

    def test_chat_titles_never_go_to_llm(self):
        info = _block_info(FocusBlock("active", "Weixin.exe", "张三", 0, 600, 600))
        self.assertEqual(info["软件"], "微信")
        self.assertNotIn("张三", str(info))
        code = _block_info(FocusBlock("active", "Code.exe", "a.py - p - Visual Studio Code", 0, 600, 600))
        self.assertIn("a.py", code["窗口标题"])


class QuietTest(unittest.TestCase):
    def test_quiet_blocks_without_eating_cooldown(self):
        clock = {"t": 0.0}
        reason = {"r": "麦克风正在被 wemeetapp 使用（开会/通话中）"}
        logs, spawned = [], []
        n = Notifier(900, clock=lambda: clock["t"], quiet_fn=lambda: reason["r"], log_fn=logs.append)
        self.assertFalse(n.spawn(lambda: spawned.append(1)))
        self.assertFalse(n.spawn(lambda: spawned.append(1)))
        self.assertEqual(len(logs), 1)                     # 同一个原因只记一次
        self.assertIn("防社死", logs[0])
        reason["r"] = None                                 # 会开完了
        clock["t"] = 60
        self.assertTrue(n.spawn(lambda: mock.Mock(poll=lambda: 0)))

    def test_guardian_retries_after_meeting(self):
        """开会期间 L2 被拦下：不算「已提醒过」，会后照常提醒。"""
        t = {"now": T0}
        reason = {"r": "前台是腾讯会议"}
        sent = []
        n = Notifier(900, clock=lambda: t["now"], quiet_fn=lambda: reason["r"])
        g = Guardian(frozenset({2}), n, spawn_nudge=lambda p: sent.append(p) or mock.Mock(poll=lambda: 0),
                     profile_fn=lambda now: None, log_fn=lambda line: None)
        g.closed(T0, T0 + 1200, "active", "Code.exe", "a.py - p - Visual Studio Code")
        cur = (T0 + 1200, T0 + 1200 + 16 * 60, "active", "Weixin.exe", "项目群")
        t["now"] = cur[1]
        self.assertIsNone(g.check(t["now"], cur))
        reason["r"] = None
        t["now"] += 60
        self.assertEqual(g.check(t["now"], (*cur[:1], t["now"], *cur[2:])), "L2")
        self.assertEqual(len(sent), 1)

    def test_detection_errors_mean_ok_to_speak(self):
        with mock.patch.object(quiet, "fullscreen_reason", side_effect=OSError("坏了")), \
                mock.patch.object(quiet, "media_in_use", return_value=None), \
                mock.patch.object(quiet, "foreground_meeting", return_value=None):
            self.assertIsNone(quiet.quiet_reason())

    def test_reasons(self):
        with mock.patch.object(quiet, "fullscreen_reason", return_value=None), \
                mock.patch.object(quiet, "media_in_use", return_value="麦克风正在被 Teams 使用（开会/通话中）"):
            self.assertIn("麦克风", quiet.quiet_reason())
        self.assertEqual(quiet._app_label(r"C:#Program Files#Tencent#WeMeet#wemeetapp.exe"), "wemeetapp")
        self.assertEqual(quiet._app_label("Microsoft.WindowsSoundRecorder_8wekyb3d8bbwe"),
                         "Microsoft.WindowsSoundRecorder")


class LifecycleTest(unittest.TestCase):
    def test_run_stops_when_asked(self):
        snaps = iter(lambda: Snapshot("active", "Code.exe", "", "a.py", 1), None)
        t = Tracker(open_db(":memory:"), 0.01, 300, False, snapshot_fn=lambda _i: next(snaps))
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 3
        started = time.monotonic()
        t.run(None, stop_check=stop)                       # 没有时长上限，全靠停止信号
        self.assertLess(time.monotonic() - started, 2)

    def test_pid_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(tracker, "PID_PATH", Path(d) / "t.pid"):
            tracker.write_pid()
            self.assertEqual(tracker.read_pid(), __import__("os").getpid())
            tracker.remove_pid()
            self.assertIsNone(tracker.read_pid())

    def test_last_write_age(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "t.db"
            conn = open_db(db)
            conn.execute("INSERT INTO sessions(started_at, poll_interval) VALUES (?, 1)", (time.time(),))
            conn.execute("INSERT INTO activities(session_id, start_ts, end_ts, state, process_name, exe_path,"
                         " window_title, pid, title_key) VALUES (1,?,?,'active','a.exe','','x',1,'x')",
                         (time.time() - 100, time.time() - 10))
            conn.commit()
            conn.close()
            self.assertAlmostEqual(tracker.last_write_age(db), 10, delta=3)
            self.assertIsNone(tracker.last_write_age(Path(d) / "没有.db"))


class DistractionListTest(unittest.TestCase):
    def test_builtin_targets(self):
        cases = {("Feishu.exe", "x"): "飞书", ("DingTalk.exe", "x"): "钉钉", ("Telegram.exe", "x"): "Telegram",
                 ("msedge.exe", "如何评价…… - 知乎 - Microsoft Edge"): "知乎",
                 ("chrome.exe", "general | Slack - Google Chrome"): "Slack",
                 ("chrome.exe", "Home / X - Google Chrome"): "Twitter/X",
                 ("chrome.exe", "r/python - Reddit - Google Chrome"): "Reddit",
                 ("chrome.exe", "sqlite3 文档 - Google Chrome"): None}
        for (proc, title), want in cases.items():
            self.assertEqual(target(proc, title), want, title)


if __name__ == "__main__":
    unittest.main()
