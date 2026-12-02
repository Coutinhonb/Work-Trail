"""2026-12-03 第三轮体检（提醒触发逻辑）：放手看/读、分心名单误伤、L2 马后炮、高免疫豁免、
L1 护卫认网站、睡眠边界、L4① 放宽、断点结束时间。全部为虚构数据、假时钟，不联网、不起子进程。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant import detect_return_event, exempt_targets, find_return_breakpoint, guard_for  # noqa: E402
from distractions import target  # noqa: E402
from insights import Segment, absorb_passive, build_focus_blocks  # noqa: E402
from test_auto_trigger import drive  # noqa: E402
from test_levels import BILI, CODE, DOC, T0, WX, Sim, profile  # noqa: E402
from tracker import Snapshot, Tracker, open_db  # noqa: E402

CODE_B = ("Code.exe", "utils.py - demo-proj - Visual Studio Code")
BILI_2 = ("msedge.exe", "下一集_哔哩哔哩_bilibili - Microsoft Edge")
DOC_2 = ("msedge.exe", "sqlite3 文档 第二页 - Microsoft Edge")
EXPLORER = ("explorer.exe", "demo-proj")
TERM = ("WindowsTerminal.exe", "PowerShell")
WEIBO = ("msedge.exe", "首页 - 微博 - Microsoft Edge")


def blocks_of(plan, now_marker=True):
    """plan = [(分钟, (进程, 标题) / "idle" / "lock"), ...] → (专注块, 结束时刻)"""
    segs, t = [], T0
    for m, what in plan:
        if what == "idle":
            st, p, ti = "idle", "[空闲]", ""
        elif what == "lock":
            st, p, ti = "no_window", "[锁屏]", ""
        else:
            st, (p, ti) = "active", what
        segs.append(Segment(t, t + m * 60, st, p, ti))
        t += m * 60
    if now_marker:
        segs.append(Segment(t, t, "idle", "[现在]", ""))
    return build_focus_blocks(absorb_passive(segs)), t


class PassiveTest(unittest.TestCase):
    """第 1 条：只看不动手不算离开。"""

    def test_absorb_rules(self):
        def seg(m0, m1, state, what=("", "")):
            return Segment(T0 + m0 * 60, T0 + m1 * 60, state, *what)
        same = absorb_passive([seg(0, 5, "active", DOC), seg(5, 13, "idle"), seg(13, 20, "active", DOC)])
        self.assertTrue(all(s.state == "active" and s.title == DOC[1] for s in same))
        autoplay = absorb_passive([seg(0, 3, "active", BILI), seg(3, 20, "idle"), seg(20, 22, "active", BILI_2)])
        self.assertEqual(autoplay[1].title, BILI[1])                 # 连播换集：同一个分心目标也算延续
        for bad in ([seg(0, 5, "active", DOC), seg(5, 13, "idle"), seg(13, 20, "active", CODE)],      # 换了窗口
                    [seg(0, 5, "active", DOC), seg(5, 40, "idle"), seg(40, 45, "active", DOC)],       # 满 30 分钟
                    [seg(0, 5, "active", DOC), seg(5, 8, "idle"), seg(8, 12, "no_window"),
                     seg(12, 13, "idle"), seg(13, 20, "active", DOC)],                                  # 中途锁屏
                    [seg(0, 5, "active", DOC), seg(5, 13, "idle")]):                                    # 还没回来
            self.assertIn("idle", [s.state for s in absorb_passive(bad)])

    def test_hands_off_video_triggers_l2_when_mouse_moves(self):
        """写代码 20 → B 站 3 → 放手看 25 → 动鼠标：放手期间不出声，一动鼠标就提醒。"""
        s = Sim().run([(20, CODE), (3, BILI), (25, "idle"), (5, BILI)])
        self.assertEqual(s.actions[0], ("L2", 48))
        self.assertEqual(s.payloads[0]["task"], CODE[1])

    def test_reading_pause_does_not_split_work(self):
        s = Sim().run([(6, DOC), (8, "idle"), (6, DOC), (20, BILI)])
        self.assertEqual(s.actions[0][0], "L2")

    def test_l1_reading_two_pages_is_one_session(self):
        blocks, now = blocks_of([(6, DOC), (8, "idle"), (6, DOC), (30, "lock")])
        self.assertIsNotNone(detect_return_event(blocks, now))
        blocks, now = blocks_of([(6, DOC), (8, "idle"), (6, DOC_2), (30, "lock")])
        self.assertIsNone(detect_return_event(blocks, now))           # 换了页面不是「同一件事」，照旧

    def test_tracker_autoplay_is_watching_not_away(self):
        """L1：B 站放手看 20 分钟（自动连播换了一集），回来不算「离开后回归」。"""
        bili = Snapshot("active", "msedge.exe", "C:\\fake\\msedge.exe", BILI[1], 3)
        bili2 = Snapshot("active", "msedge.exe", "C:\\fake\\msedge.exe", BILI_2[1], 3)
        idle = Snapshot("idle", "[空闲]", "", "", 0)
        calls = []
        drive(open_db(":memory:"), [(600, bili), (1200, idle), (30, bili2)], calls.append)
        self.assertEqual(calls, [])


class DistractionListTest(unittest.TestCase):
    """第 2 条：创作类软件不看标题；英文通用词只认独立片段。"""

    def test_work_files_are_not_distractions(self):
        for proc, title in [("Code.exe", "bilibili_api.py - crawler - Visual Studio Code"),
                            ("WINWORD.EXE", "小红书投放方案.docx - Word"),
                            ("Code.exe", "slack_bot.py - demo - Visual Studio Code"),
                            ("msedge.exe", "docs / xlsx 导出说明 - Microsoft Edge"),
                            ("msedge.exe", "How to build a Discord bot - Medium - Microsoft Edge")]:
            self.assertIsNone(target(proc, title), title)

    def test_real_sites_still_detected(self):
        self.assertEqual(target("msedge.exe", "Home / X - Microsoft Edge"), "Twitter/X")
        self.assertEqual(target("chrome.exe", "general (Channel) - Team - Slack - Google Chrome"), "Slack")
        self.assertEqual(target("msedge.exe", "Discord | #general | 某服务器 - Microsoft Edge"), "Discord")
        self.assertEqual(target("msedge.exe", "Telegram Web - Microsoft Edge"), "Telegram")
        self.assertEqual(target("qyclient.exe", "爱奇艺"), "爱奇艺")                      # 桌面客户端照样认
        self.assertEqual(target(*BILI), "哔哩哔哩")
        self.assertEqual(target("Weixin.exe", "bilibili 分享群"), "微信")


class L2StillDriftingTest(unittest.TestCase):
    """第 3 条：此刻已经在正事里，就不催回旧事。"""

    def test_new_work_is_not_called_back(self):
        self.assertEqual(Sim().run([(20, CODE), (9, WX), (7, CODE_B)]).actions, [])

    def test_no_late_nudge_after_cooldown(self):
        s = Sim()
        s.notifier.spoke_at = T0 + 22 * 60                  # 冷却到第 37 分钟
        s.run([(20, CODE), (16, BILI), (10, CODE_B)])
        self.assertEqual(s.actions, [])


class ExemptTest(unittest.TestCase):
    """第 4B + 8 条：高免疫目标是正事的延续，结束时间推到离开它那一刻。"""

    def test_drift_clock_starts_after_exempt_app(self):
        s = Sim(prof=profile({"微信": "高"})).run([(12, DOC), (8, WX), (20, BILI)])
        self.assertEqual(s.actions[0], ("L2", 35))         # 离开微信（第 20 分钟）后满 15 分钟
        self.assertEqual(s.payloads[0]["task"], DOC[1])    # 微信不当断点
        self.assertEqual(s.payloads[0]["task_min"], 12)    # 微信时长不算进正事
        self.assertEqual(s.payloads[0]["where"], [["哔哩哔哩", 15]])

    def test_exempt_app_does_not_break_session(self):
        blocks, now = blocks_of([(6, DOC), (8, WX), (6, CODE), (30, "lock")])
        self.assertIsNone(detect_return_event(blocks, now))
        ev = detect_return_event(blocks, now, frozenset({"微信"}))
        self.assertEqual(ev.breakpoint.process, "Code.exe")
        self.assertEqual(round(ev.breakpoint.active_sec / 60), 12)

    def test_exempt_targets_from_profile(self):
        self.assertEqual(exempt_targets(profile({"微信": "高", "哔哩哔哩": "低"})), frozenset({"微信"}))
        self.assertEqual(exempt_targets(None), frozenset())
        self.assertEqual(exempt_targets({"tags": "坏了"}), frozenset())

    def test_session_end_includes_short_work_windows(self):
        blocks, _ = blocks_of([(20, CODE), (40 / 60, TERM), (5, WEIBO)])
        bp = find_return_breakpoint(blocks)[0]
        self.assertAlmostEqual((bp.end - T0) / 60, 20 + 40 / 60)
        self.assertEqual(bp.process, "Code.exe")


class GuardSourceTest(unittest.TestCase):
    """第 5 条：L1 护卫认得网站类死穴，打断源取第一个分心目标，代表窗口不被路过的小窗口顶替。"""

    def test_website_weak_spot(self):
        blocks, now = blocks_of([(20, CODE), (10, BILI), (20, "lock")])
        ev = detect_return_event(blocks, now)
        self.assertEqual(guard_for(ev, profile({"哔哩哔哩": "低"}), now).weak_app, "哔哩哔哩")

    def test_cut_by_skips_passing_windows(self):
        for gap in (1, 0.8):
            blocks, now = blocks_of([(30, CODE), (gap, EXPLORER), (10, WX), (30, "lock")])
            ev = detect_return_event(blocks, now)
            self.assertEqual(ev.breakpoint.process, "Code.exe", gap)
            self.assertEqual(ev.cut_by.process, "Weixin.exe", gap)
            self.assertEqual(guard_for(ev, profile({"微信": "低"}), now).weak_app, "微信")

    def test_lunch_has_no_cut_by(self):
        blocks, now = blocks_of([(30, CODE), (60, "lock")])
        self.assertIsNone(detect_return_event(blocks, now).cut_by)


class SleepTest(unittest.TestCase):
    """第 6 条：睡眠没经过锁屏，也算离开。"""

    def test_guardian_sees_sleep_as_away(self):
        g = mock.Mock()
        snaps = iter([Snapshot("active", "Code.exe", "C:\\fake\\Code.exe", CODE[1], 1)] * 30
                     + [Snapshot("active", "msedge.exe", "C:\\fake\\msedge.exe", BILI[1], 3)] * 5)
        clock = {"t": T0}
        t = Tracker(open_db(":memory:"), 1.0, 300, False, snapshot_fn=lambda _i: next(snaps),
                    clock=lambda: clock["t"], guardian=g)
        for i in range(35):
            if i == 30:
                clock["t"] += 2400                       # 直接睡了 40 分钟，醒来没有锁屏
            t.tick()
            clock["t"] += 1
        states = [c.args[2] for c in g.closed.call_args_list]
        self.assertIn("no_window", states)

    def test_no_drift_after_sleep(self):
        s = Sim()
        s.run([(20, CODE)])
        s.g.closed(s.t, s.t + 40 * 60, "no_window", "[睡眠]", "")
        s.t += 40 * 60
        s.run([(10, BILI)])
        self.assertEqual(s.actions, [])


MID = profile({"微信": "中"})      # 画像已就绪、微信免疫力中等：微信打断计入 L4①


class FragmentationTest(unittest.TestCase):
    """第 7 条：回到任意正事都算；两端都是正事；窗口期内正事满 10 分钟；只在刚回来时判定。"""

    def test_alternating_files(self):
        plan = []
        for f in (CODE, CODE_B, CODE, CODE_B, CODE):
            plan += [(6, f), (2, WX)]
        s = Sim(prof=MID).run(plan[:-1])
        self.assertEqual(s.actions[0][0], "L4a")

    def test_doc_then_chat_then_code(self):
        s = Sim(prof=MID).run([(12, CODE)] + [(2, DOC), (1.5, WX), (6, CODE)] * 3)
        self.assertEqual(s.actions[0][0], "L4a")

    def test_needs_ten_minutes_of_work_in_window(self):
        """冷启动、高频回消息但正事太少：40 分钟里正事不满 10 分钟，不熔断。"""
        s = Sim(prof=MID).run([(1, CODE), (4, WX)] * 10)          # 每 5 分钟只干 1 分钟正事
        self.assertEqual(s.actions, [])

    def test_passing_window_is_not_a_return(self):
        """微信 → 路过 30 秒的资源管理器 → 微信：不算回到正事。"""
        s = Sim(prof=MID).run([(12, CODE)] + [(2, WX), (0.5, EXPLORER), (2, WX), (4, CODE)] * 2)
        self.assertEqual(s.actions, [])

    def test_fires_right_after_return_and_mutes_in_cooldown(self):
        """第三次回来满 1 分钟时判定；冷却中不发通知，但照样静音（和原设计一致），之后不再重复。"""
        s = Sim(prof=MID)
        s.notifier.spoke_at = T0 + 20 * 60               # 冷却到第 35 分钟
        s.run([(12, CODE)] + [(2, WX), (3, CODE)] * 2 + [(2, WX), (20, CODE)])
        self.assertEqual(s.actions, [("L4a", 25)])
        self.assertEqual(s.payloads, [])
        self.assertIn("未发通知", s.logs[0])


if __name__ == "__main__":
    unittest.main()
