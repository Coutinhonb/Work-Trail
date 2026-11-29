"""长期偏好画像测试。全部为虚构数据，不联网；数据库用临时目录，不碰真实 timeline.db。"""
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import habits  # noqa: E402
from canvas import analyze, baseline_text, demo_day, render_markdown, vibe_payload  # noqa: E402
from habits import (DayData, build_profile, demo_history, make_day, needs_rebuild,  # noqa: E402
                    project_of, read_profile, summary_payload, write_profile)
from insights import FocusBlock, Segment, build_focus_blocks  # noqa: E402
from llm import LLMUnavailable  # noqa: E402

TODAY = datetime(2026, 11, 30)          # 周一
WINDOW = (TODAY - timedelta(days=21), TODAY)


def blk(proc, title):
    return FocusBlock("active", proc, title, 0, 600, 600)


class DemoHistoryTest(unittest.TestCase):
    """3 周虚构历史：规律是「上午 9:30–11:30 深度编码，下午被微信反复拉走」。"""

    @classmethod
    def setUpClass(cls):
        cls.days = demo_history(TODAY, 21)
        cls.profile = build_profile(cls.days, WINDOW, offline=True)

    def test_weekends_have_no_data(self):
        self.assertEqual(len(self.days), 15)
        self.assertTrue(all(d.day.weekday() < 5 for d in self.days))

    def test_golden_hours(self):
        g = self.profile["tags"]["golden_hours"]["evidence"]
        self.assertEqual((g["start"], g["end"]), ("09:30", "11:30"))
        self.assertGreaterEqual(g["hit_rate"], 0.6)       # 约五分之一的日子开会

    def test_wechat_is_low_immunity(self):
        top = self.profile["tags"]["interrupters"]["evidence"][0]
        self.assertEqual(top["app"], "微信")
        self.assertEqual(top["immunity"], "低")
        self.assertTrue(0.3 <= top["fail_rate"] <= 0.7)

    def test_projects_and_companions(self):
        ps = self.profile["tags"]["projects"]["evidence"]
        self.assertEqual(ps[0]["name"], "atlas-app")
        self.assertIn("Chrome", [c["app"] for c in ps[0]["companions"]])
        self.assertNotIn("微信", [c["app"] for p in ps for c in p["companions"]])

    def test_offline_summary(self):
        s = self.profile["summary"]
        self.assertEqual(s["source"], "本地规则")
        self.assertIn("09:30", s["text"])
        self.assertIn("微信", s["text"])

    def test_payload_has_no_titles_or_dates(self):
        tags = self.profile["tags"]
        text = json.dumps(summary_payload(tags, 15), ensure_ascii=False)
        for leak in (".py", "Visual Studio Code", "Outlook", "2026", "项目群", "\\"):
            self.assertNotIn(leak, text)


class ColdStartTest(unittest.TestCase):
    def test_too_few_days_skips_llm(self):
        days = demo_history(TODAY, 3)                      # 只有 2~3 个工作日
        days = [d for d in days][:2]
        with mock.patch.object(habits, "chat_json") as fake:
            p = build_profile(days, WINDOW, offline=False)
        fake.assert_not_called()
        self.assertEqual(p["status"], "collecting")
        self.assertEqual(p["tags"], {})
        self.assertIn("数据采集中", p["summary"]["text"])

    def test_short_days_are_not_valid(self):
        segs = [Segment(TODAY.timestamp() + 9 * 3600, TODAY.timestamp() + 9 * 3600 + 1800,
                        "active", "Code.exe", "a.py - demo - Visual Studio Code")]
        self.assertFalse(make_day(TODAY, segs).valid)      # 只专注了半小时


class LockedTagTest(unittest.TestCase):
    def test_locked_tag_and_summary_survive_rebuild(self):
        days = demo_history(TODAY, 21)
        old = build_profile(days, WINDOW, offline=True)
        old["tags"]["golden_hours"].update(text="我自己写的：其实我晚上效率最高。", locked=True)
        old["summary"].update(text="手写总结", locked=True)
        new = build_profile(days, WINDOW, offline=True, old=old)
        self.assertEqual(new["tags"]["golden_hours"]["text"], "我自己写的：其实我晚上效率最高。")
        self.assertEqual(new["summary"]["text"], "手写总结")
        self.assertFalse(new["tags"]["interrupters"]["locked"])

    def test_unlocked_edits_are_overwritten(self):
        days = demo_history(TODAY, 21)
        old = build_profile(days, WINDOW, offline=True)
        old["tags"]["golden_hours"]["text"] = "随手改的"
        new = build_profile(days, WINDOW, offline=True, old=old)
        self.assertNotEqual(new["tags"]["golden_hours"]["text"], "随手改的")


class SummaryLLMTest(unittest.TestCase):
    def setUp(self):
        self.days = demo_history(TODAY, 21)

    def test_llm_failure_falls_back(self):
        with mock.patch.object(habits, "chat_json", side_effect=LLMUnavailable("断网")):
            p = build_profile(self.days, WINDOW, offline=False, quiet=True)
        self.assertEqual(p["summary"]["source"], "本地规则")

    def test_bad_field_falls_back(self):
        with mock.patch.object(habits, "chat_json", return_value={"vibe": "字段名不对"}):
            p = build_profile(self.days, WINDOW, offline=False, quiet=True)
        self.assertEqual(p["summary"]["source"], "本地规则")

    def test_llm_summary_is_length_capped(self):
        with mock.patch.object(habits, "chat_json",
                               return_value={"summary": "很长" * 100, "_model": "deepseek-flash"}):
            p = build_profile(self.days, WINDOW, offline=False)
        self.assertLessEqual(len(p["summary"]["text"]), habits.SUMMARY_MAX_CHARS)
        self.assertEqual(p["summary"]["source"], "deepseek-flash")


class ProjectParseTest(unittest.TestCase):
    def test_editors(self):
        self.assertEqual(project_of(blk("Code.exe", "main.py - demo-proj - Visual Studio Code")), "demo-proj")
        self.assertEqual(project_of(blk("Code.exe", "demo-proj - Visual Studio Code")), "demo-proj")
        self.assertEqual(project_of(blk("Cursor.exe", "a.ts - web-ui - Cursor")), "web-ui")
        self.assertEqual(project_of(blk("pycharm64.exe", "demo-proj – main.py")), "demo-proj")

    def test_non_editors(self):
        self.assertIsNone(project_of(blk("chrome.exe", "文档 - 某网站 - Google Chrome")))
        self.assertIsNone(project_of(blk("Code.exe", "Visual Studio Code")))


class ProfileFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "profile.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, status, built: datetime):
        write_profile({"status": status, "built_at": built.isoformat()}, self.path)

    def test_missing_or_corrupt_needs_rebuild(self):
        self.assertTrue(needs_rebuild(self.path))
        self.path.write_text("{坏掉的 json", encoding="utf-8")
        self.assertTrue(needs_rebuild(self.path))
        self.assertIsNone(read_profile(self.path))

    def test_ready_rebuilds_weekly(self):
        now = datetime(2026, 11, 30, 12)
        self._write("ready", now - timedelta(days=6))
        self.assertFalse(needs_rebuild(self.path, now.timestamp()))
        self._write("ready", now - timedelta(days=7, minutes=1))
        self.assertTrue(needs_rebuild(self.path, now.timestamp()))

    def test_collecting_rebuilds_daily(self):
        now = datetime(2026, 11, 30, 12)
        self._write("collecting", now - timedelta(hours=23))
        self.assertFalse(needs_rebuild(self.path, now.timestamp()))
        self._write("collecting", now - timedelta(hours=25))
        self.assertTrue(needs_rebuild(self.path, now.timestamp()))

    def test_fresh_profile_spawns_nothing(self):
        self._write("ready", datetime.now())
        with mock.patch.object(habits.subprocess, "Popen") as fake:
            self.assertIsNone(habits.spawn_background_build(self.path))
        fake.assert_not_called()

    def test_stale_profile_spawns_silent_child(self):
        with mock.patch.object(habits.subprocess, "Popen") as fake:
            habits.spawn_background_build(self.path)
        args, kwargs = fake.call_args
        self.assertIn("--quiet", args[0])
        self.assertEqual(kwargs["stdin"], habits.subprocess.DEVNULL)


class LoadDaysTest(unittest.TestCase):
    def test_reads_db_and_splits_across_midnight(self):
        from tracker import open_db
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            conn = open_db(db)
            conn.execute("INSERT INTO sessions(started_at, poll_interval) VALUES (0, 1)")
            d1 = TODAY - timedelta(days=2)
            start = d1.timestamp() + 23 * 3600                 # 23:00 开始，跨零点写到次日 01:00
            conn.execute("INSERT INTO activities(session_id, start_ts, end_ts, state, process_name,"
                         " exe_path, window_title, pid, title_key) VALUES (1,?,?,?,?,?,?,?,?)",
                         (start, start + 7200, "active", "Code.exe", "", "", 1,
                          "a.py - demo - Visual Studio Code"))
            conn.commit()
            conn.close()
            days = habits.load_days(TODAY - timedelta(days=3), 3, db)
        self.assertEqual([d.day for d in days], [d1, d1 + timedelta(days=1)])
        self.assertAlmostEqual(days[0].report.focus_sec, 3600)
        self.assertAlmostEqual(days[1].report.focus_sec, 3600)


class BaselineTest(unittest.TestCase):
    def test_baseline_median(self):
        b = habits.baseline_from(demo_history(TODAY, 14))
        self.assertGreaterEqual(b["days"], 3)
        self.assertGreater(b["frag_index"], 0)

    def test_no_baseline_with_few_days(self):
        self.assertIsNone(habits.baseline_from(demo_history(TODAY, 14)[:2]))

    def test_baseline_text(self):
        b = {"days": 10, "frag_index": 2.0, "focus_sec": 3 * 3600}
        self.assertIn("2.0 倍", baseline_text(4.0, b))
        self.assertIn("差不多", baseline_text(2.2, b))
        self.assertIn("专注得多", baseline_text(1.0, b))

    def test_canvas_shows_baseline(self):
        r = analyze(build_focus_blocks(demo_day(TODAY)), TODAY)
        r.baseline = {"days": 10, "frag_index": 2.0, "focus_sec": 3 * 3600}
        md = render_markdown(r, "点评", "本地规则")
        self.assertIn("对比平时", md)
        self.assertIn("平时 3小时0分", md)
        self.assertEqual(vibe_payload(r)["平时_碎片化指数"], 2.0)

    def test_canvas_without_baseline_unchanged(self):
        r = analyze(build_focus_blocks(demo_day(TODAY)), TODAY)
        self.assertNotIn("对比平时", render_markdown(r, "点评", "本地规则"))
        self.assertNotIn("平时_碎片化指数", vibe_payload(r))


class TrackerMaintenanceTest(unittest.TestCase):
    """tracker 主循环的低频维护：会被调用，出错也不影响记录。"""

    def _tracker(self):
        from tracker import Snapshot, Tracker, open_db
        snap = Snapshot("active", "editor.exe", "C:\\fake\\editor.exe", "notes.md - 编辑器", 1)
        return Tracker(open_db(":memory:"), 0.01, 300, False, snapshot_fn=lambda _t: snap)

    def test_maintenance_runs_and_errors_are_swallowed(self):
        calls = []

        def boom():
            calls.append(time.monotonic())
            raise RuntimeError("画像模块坏了")
        t = self._tracker()
        with mock.patch("sys.stderr"):
            t.run(0.3, maintenance=boom, maintenance_every=0.1)
        self.assertGreaterEqual(len(calls), 2)
        rows = t.conn.execute("SELECT count(*) FROM activities").fetchone()[0]
        self.assertEqual(rows, 1)                          # 记录照常进行


if __name__ == "__main__":
    unittest.main()
