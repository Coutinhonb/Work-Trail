"""Phase 4：唤醒助理的长期记忆（护卫模式）测试。全部为虚构数据，不联网。"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import assistant  # noqa: E402
from assistant import (MAX_CHARS, build_context, decide, detect_return_event, guard_for,  # noqa: E402
                       load_profile, offline_decide, scenario)

NOW = datetime(2026, 11, 30, 10, 0).timestamp()       # 周一上午 10:00


def profile(start="09:30", end="11:30", wx_immunity="低", built=None):
    return {"status": "ready", "built_at": (built or datetime.fromtimestamp(NOW)).isoformat(),
            "tags": {"golden_hours": {"evidence": {"start": start, "end": end}},
                     "interrupters": {"evidence": [{"app": "微信", "immunity": wx_immunity,
                                                    "fail_rate": 0.5}]}}}


def event(name="meeting"):
    return detect_return_event(scenario(name, NOW), NOW)


class LoadProfileTest(unittest.TestCase):
    """冷启动兜底：任何不可用的画像都当作没有，绝不抛异常。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "profile.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, data):
        self.path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False),
                             encoding="utf-8")

    def test_missing_file(self):
        self.assertIsNone(load_profile(self.path, NOW))

    def test_corrupt_or_wrong_shape(self):
        for bad in ("{坏掉", "[]", json.dumps({"status": "ready"}), json.dumps({"status": "ready",
                    "tags": {}, "built_at": "不是日期"})):
            with self.subTest(bad):
                self._write(bad)
                self.assertIsNone(load_profile(self.path, NOW))

    def test_collecting_is_ignored(self):
        p = profile()
        p["status"] = "collecting"
        self._write(p)
        self.assertIsNone(load_profile(self.path, NOW))

    def test_too_old_is_ignored(self):
        self._write(profile(built=datetime.fromtimestamp(NOW) - timedelta(days=31)))
        self.assertIsNone(load_profile(self.path, NOW))

    def test_ready_profile_loads(self):
        self._write(profile())
        self.assertEqual(load_profile(self.path, NOW)["status"], "ready")

    def test_real_habits_output_is_compatible(self):
        """habits.py 真正生成的画像，助理能直接读懂。"""
        import habits
        today = datetime(2026, 11, 30)
        p = habits.build_profile(habits.demo_history(today, 21), (today - timedelta(days=21), today),
                                 offline=True, now=NOW)
        habits.write_profile(p, self.path)
        g = guard_for(event(), load_profile(self.path, NOW), NOW)
        self.assertEqual(g.golden_span, "09:30-11:30")
        self.assertEqual(g.weak_app, "微信")


class GuardTest(unittest.TestCase):
    def test_no_profile_means_no_guard_and_old_context(self):
        ev = event()
        self.assertIsNone(guard_for(ev, None, NOW))
        self.assertNotIn("长期画像", build_context(ev, None))
        self.assertEqual(build_context(ev, None), build_context(ev))

    def test_golden_hours_and_weak_app(self):
        g = guard_for(event("meeting"), profile(), NOW)
        self.assertTrue(g.active)
        self.assertEqual(g.golden_left_min, 90)
        self.assertEqual(g.weak_app, "微信")            # 会议场景里，是群聊把你从断点拉走的
        self.assertEqual(g.reasons, ["黄金时段", "微信"])

    def test_lunch_is_not_cut_by_an_app(self):
        g = guard_for(event("lunch"), profile(), NOW)
        self.assertIsNone(g.weak_app)                    # 是去吃饭（空闲），不是被软件拉走
        self.assertEqual(g.golden_span, "09:30-11:30")

    def test_outside_golden_and_high_immunity_is_normal(self):
        g = guard_for(event(), profile("14:00", "16:00", wx_immunity="高"), NOW)
        self.assertFalse(g.active)
        self.assertFalse(build_context(event(), g)["长期画像"]["护卫模式"])

    def test_golden_almost_over_is_not_guarded(self):
        g = guard_for(event(), profile("08:00", "10:05", wx_immunity="高"), NOW)
        self.assertFalse(g.active)

    def test_hand_broken_fields_do_not_crash(self):
        p = profile()
        p["tags"]["golden_hours"]["evidence"] = {"start": "九点", "end": None}
        p["tags"]["interrupters"]["evidence"] = "乱写的"
        g = guard_for(event(), p, NOW)
        self.assertFalse(g.active)

    def test_context_has_no_paths(self):
        text = json.dumps(build_context(event(), guard_for(event(), profile(), NOW)), ensure_ascii=False)
        self.assertNotIn("\\", text)
        self.assertIn("还剩约 90 分钟", text)


class GuardMessageTest(unittest.TestCase):
    def test_offline_guard_messages(self):
        for name, must in (("meeting", "微信先放放"), ("lunch", "黄金时段还剩90分钟")):
            with self.subTest(name):
                ev = event(name)
                msg = offline_decide(ev, guard_for(ev, profile(), NOW))["message"]
                self.assertIn(must, msg)
                self.assertLessEqual(len(msg), MAX_CHARS, msg)

    def test_offline_without_guard_unchanged(self):
        ev = event()
        normal = guard_for(ev, profile("14:00", "16:00", "高"), NOW)
        self.assertEqual(offline_decide(ev, normal), offline_decide(ev))

    def test_vague_still_asks(self):
        ev = event("vague")
        self.assertEqual(offline_decide(ev, guard_for(ev, profile(), NOW))["action"], "ask")

    def test_llm_gets_profile_and_guard_rules(self):
        ev = event()
        ok = {"action": "remind", "message": "黄金时段还剩 90 分钟，微信先放放", "_model": "deepseek-flash"}
        with mock.patch("assistant.chat_json", return_value=ok) as fake:
            decide(ev, offline=False, guard=guard_for(ev, profile(), NOW))
        system, user = fake.call_args[0][:2]
        self.assertIn("护卫", system)
        self.assertIn('"护卫模式": true', user)

    def test_llm_failure_falls_back_to_guarded_rule(self):
        ev = event()
        with mock.patch("assistant.chat_json", side_effect=assistant.LLMUnavailable("断网")), \
                mock.patch("builtins.print"):
            result = decide(ev, offline=False, guard=guard_for(ev, profile(), NOW))
        self.assertEqual(result["_model"], "本地规则")
        self.assertIn("微信先放放", result["message"])


if __name__ == "__main__":
    unittest.main()
