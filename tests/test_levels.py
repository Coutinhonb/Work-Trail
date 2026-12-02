"""L2–L4 分级提醒（levels.py）。全部为虚构数据、假时钟，不联网、不起子进程。"""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import levels  # noqa: E402
from levels import Guardian, enabled_levels, make_guardian  # noqa: E402
from tracker import Notifier, Snapshot, Tracker, open_db  # noqa: E402

T0 = datetime(2026, 11, 30, 14, 0).timestamp()
CODE = ("Code.exe", "insights.py - demo-proj - Visual Studio Code")
DOC = ("msedge.exe", "sqlite3 文档 - Microsoft Edge")
WX = ("Weixin.exe", "项目群")
BILI = ("msedge.exe", "某个视频_哔哩哔哩_bilibili - Microsoft Edge")


def profile(imm=None, golden=None):
    """imm = {"微信": "高", ...}；golden = ("13:30", "16:00")"""
    tags = {"interrupters": {"evidence": [{"app": a, "immunity": i, "fail_rate": 0.5 if i == "低" else 0.1}
                                          for a, i in (imm or {}).items()]}}
    if golden:
        tags["golden_hours"] = {"evidence": {"start": golden[0], "end": golden[1]}}
    return {"status": "ready", "tags": tags}


class Sim:
    """按计划回放窗口，像 tracker 一样：片段结束时 closed()，切换时和每 60 秒 check()。"""

    def __init__(self, lv=levels.ALL_LEVELS, prof=None):
        self.t = T0
        self.notifier = Notifier(900, clock=lambda: self.t)
        self.payloads, self.logs, self.actions = [], [], []
        self.g = Guardian(frozenset(lv), self.notifier, spawn_nudge=self._spawn,
                          profile_fn=lambda now: prof, log_fn=self.logs.append)

    def _spawn(self, payload):
        self.payloads.append(payload)
        child = mock.Mock()
        child.poll.return_value = 0        # 立刻说完，退出码 0
        return child

    def run(self, plan):
        for minutes, what in plan:
            start, end = self.t, self.t + minutes * 60
            state, proc, title = ("idle", "[空闲]", "") if what == "idle" else ("active", *what)
            nxt = start
            while nxt < end:
                self.t = nxt
                act = self.g.check(self.t, (start, self.t, state, proc, title))
                if act:
                    self.actions.append((act, round((self.t - T0) / 60)))
                nxt += 60
            self.t = end
            self.g.closed(start, end, state, proc, title)
        return self


class DriftTest(unittest.TestCase):
    def test_l2_cold_start_fires_once_after_15_minutes(self):
        s = Sim(prof=None).run([(20, CODE), (40, WX)])
        self.assertEqual(s.actions[0], ("L2", 35))
        self.assertEqual([a for a, _ in s.actions], ["L2", "L4b"])   # 提醒后又过 15 分钟 → 无声退下
        self.assertEqual(len(s.payloads), 1)
        self.assertEqual(s.payloads[0]["task"], CODE[1])
        self.assertEqual(s.payloads[0]["where"][0][0], "微信")

    def test_l4b_is_silent_and_mutes(self):
        s = Sim().run([(20, CODE), (40, WX)])
        self.assertEqual(len(s.payloads), 1)                 # L4② 不再发通知
        self.assertEqual(len(s.logs), 1)
        self.assertIn("无声", s.logs[0])
        self.assertTrue(s.notifier.blocked())                # 静音中

    def test_high_immunity_app_is_exempt(self):
        """产品经理：微信是生产工具（免疫力高），泡多久都不提醒。"""
        s = Sim(prof=profile({"微信": "高"})).run([(20, CODE), (40, WX)])
        self.assertEqual(s.actions, [])

    def test_switching_to_other_work_is_not_drift(self):
        s = Sim().run([(20, CODE), (40, DOC)])
        self.assertEqual(s.actions, [])

    def test_quick_chat_then_back_is_fine(self):
        s = Sim().run([(20, CODE), (10, WX), (20, CODE)])
        self.assertEqual(s.actions, [])

    def test_leaving_the_computer_resets_drift(self):
        """离开电脑再回来是 L1 的事；回来之后在微信里，不能拿离开前的代码当断点催。"""
        s = Sim().run([(20, CODE), (15, "idle"), (30, WX)])
        self.assertEqual(s.actions, [])

    def test_level_switch_off(self):
        s = Sim(lv={1, 3, 4}).run([(20, CODE), (40, WX)])
        self.assertEqual(s.payloads, [])


class GuardTest(unittest.TestCase):
    def test_l3_short_fuse_after_long_focus(self):
        """刚专注 35 分钟（没有黄金时段也行），进了自己的死穴 B 站：5 分钟就提醒，不等 15 分钟。"""
        s = Sim(prof=profile({"哔哩哔哩": "低"})).run([(35, CODE), (20, BILI)])
        self.assertEqual(s.actions[0], ("L3", 40))
        self.assertEqual(s.payloads[0]["level"], 3)
        self.assertEqual(s.payloads[0]["target"], "哔哩哔哩")

    def test_l3_off_in_cold_start(self):
        s = Sim(prof=None).run([(35, CODE), (12, BILI)])
        self.assertEqual(s.actions, [])

    def test_l3_needs_flow_or_golden_hours(self):
        plan = [(12, CODE), (12, BILI)]
        self.assertEqual(Sim(prof=profile({"哔哩哔哩": "低"})).run(plan).actions, [])
        s = Sim(prof=profile({"哔哩哔哩": "低"}, golden=("13:30", "16:00"))).run(plan)
        self.assertEqual(s.actions[0][0], "L3")
        self.assertEqual(s.payloads[0]["golden"], "13:30-16:00")

    def test_medium_immunity_is_not_a_weak_spot(self):
        s = Sim(prof=profile({"哔哩哔哩": "中"})).run([(35, CODE), (12, BILI)])
        self.assertEqual(s.actions, [])


class FuseTest(unittest.TestCase):
    def test_l4a_after_third_real_interruption(self):
        plan = [(12, CODE)] + [(2, WX), (3, CODE)] * 3 + [(10, CODE)]
        s = Sim(prof=profile({"微信": "中"})).run(plan)
        self.assertEqual([a for a, _ in s.actions], ["L4a"])
        self.assertEqual(s.payloads[0]["level"], 4)
        self.assertEqual(s.payloads[0]["trips"], 3)
        self.assertTrue(s.notifier.blocked())

    def test_glances_do_not_count(self):
        """每次只瞄 30 秒就回来（自律型）：再多次也不熔断。"""
        plan = [(12, CODE)] + [(0.5, WX), (3, CODE)] * 6
        self.assertEqual(Sim(prof=profile({"微信": "中"})).run(plan).actions, [])

    def test_cold_start_chat_does_not_count(self):
        """冷启动：分不清微信是不是生产工具，高频回消息不熔断；刷视频照样算。"""
        self.assertEqual(Sim().run([(12, CODE)] + [(2, WX), (3, CODE)] * 3).actions, [])
        self.assertEqual(Sim().run([(12, CODE)] + [(2, BILI), (3, CODE)] * 3).actions[0][0], "L4a")

    def test_exempt_app_does_not_count(self):
        plan = [(12, CODE)] + [(2, WX), (3, CODE)] * 3
        self.assertEqual(Sim(prof=profile({"微信": "高"})).run(plan).actions, [])


class SwitchTest(unittest.TestCase):
    def test_enabled_levels(self):
        self.assertEqual(enabled_levels("1,2"), frozenset({1, 2}))
        self.assertEqual(enabled_levels("0"), frozenset())
        self.assertEqual(enabled_levels("乱写"), levels.ALL_LEVELS)
        self.assertEqual(enabled_levels(""), levels.ALL_LEVELS)
        self.assertIsNone(make_guardian(frozenset({1}), Notifier()))

    def test_tracker_feeds_guardian_and_survives_its_errors(self):
        class Spy:
            closed_n = checks = 0

            def closed(self, *a):
                Spy.closed_n += 1

            def check(self, now, cur):
                Spy.checks += 1
                raise RuntimeError("判定器坏了")
        snaps = [Snapshot("active", *CODE[:1], "C:\\fake\\Code.exe", CODE[1], 1)] * 130 + \
                [Snapshot("active", "Weixin.exe", "C:\\fake\\Weixin.exe", "项目群", 2)] * 10
        clock = {"t": T0}
        it = iter(snaps)
        t = Tracker(open_db(":memory:"), 1.0, 300, False, snapshot_fn=lambda _i: next(it),
                    clock=lambda: clock["t"], guardian=Spy())
        with mock.patch("sys.stderr"):
            for _ in snaps:
                t.tick()
                clock["t"] += 1
        self.assertEqual(Spy.closed_n, 1)                    # 代码那段结束时喂了一次
        self.assertGreaterEqual(Spy.checks, 3)               # 开始、满 60 秒、切换
        rows = t.conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
        self.assertEqual(rows, 2)                            # 判定器出错，记录照常



class PruneTest(unittest.TestCase):
    def test_old_records_are_dropped(self):
        s = Sim()
        s.g.fired[(("active", "a", "b"), T0)] = T0
        s.g.archived.add((("active", "a", "b"), T0))
        s.g.check(T0 + 2 * 86400, (T0 + 2 * 86400, T0 + 2 * 86400, "active", *CODE))
        self.assertEqual((s.g.fired, s.g.archived), ({}, set()))

if __name__ == "__main__":
    unittest.main()
