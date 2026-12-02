"""2026-12-03 回归提醒规则修正：冷却只算真出声的、断点优先离开前的任务、排除沟通/娱乐、90 分钟新鲜度。
全部为虚构数据，不联网。"""
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assistant import EXIT_SILENT, EXIT_SPOKE, detect_return_event, is_distraction  # noqa: E402
from insights import FocusBlock, Segment, build_focus_blocks  # noqa: E402
from tracker import make_return_hook  # noqa: E402

T0 = datetime(2026, 11, 30, 9, 0).timestamp()
CODE = ("Code.exe", "insights.py - demo-proj - Visual Studio Code")
EDGE = ("msedge.exe", "sqlite3 文档 - Microsoft Edge")
WX = ("Weixin.exe", "项目群")
VIDEO = ("msedge.exe", "某个视频_哔哩哔哩_bilibili - Microsoft Edge")
WPS = ("wps.exe", "周报.docx - WPS Office")


def build(plan, start=T0):
    """plan = [(分钟, (进程, 标题) 或 "idle"), ...] → (专注块, 结束时刻)"""
    t, segs = start, []
    for minutes, what in plan:
        d = minutes * 60
        if what == "idle":
            segs.append(Segment(t, t + d, "idle", "[空闲]", ""))
        else:
            segs.append(Segment(t, t + d, "active", what[0], what[1]))
        t += d
    return build_focus_blocks(segs), t


class BreakpointRulesTest(unittest.TestCase):
    def test_resumed_just_before_leaving_still_reminds(self):
        """写代码 30 分 → 查文档 5 分 → 回代码 3 分 → 吃饭 60 分：断点是代码，累计 33 分钟。"""
        blocks, now = build([(30, CODE), (5, EDGE), (3, CODE), (60, "idle")])
        ev = detect_return_event(blocks, now)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.breakpoint.process, "Code.exe")
        self.assertEqual(round(ev.breakpoint.active_sec / 60), 33)
        self.assertEqual(ev.breakpoint.start, T0)

    def test_long_chat_before_leaving_points_back_to_work(self):
        """写代码 30 分 → 微信 12 分 → 吃饭：不能提醒「接着聊微信」，要提醒写代码，并知道是被微信切走的。"""
        blocks, now = build([(30, CODE), (12, WX), (60, "idle")])
        ev = detect_return_event(blocks, now)
        self.assertEqual(ev.breakpoint.process, "Code.exe")
        self.assertEqual(ev.cut_by.process, "Weixin.exe")

    def test_only_chatting_or_video_stays_silent(self):
        for what in (WX, VIDEO):
            blocks, now = build([(5, WPS), (25, what), (30, "idle")])
            self.assertIsNone(detect_return_event(blocks, now), what)

    def test_ordinary_browser_work_is_kept(self):
        blocks, now = build([(25, EDGE), (30, "idle")])
        self.assertEqual(detect_return_event(blocks, now).breakpoint.process, "msedge.exe")

    def test_stale_deep_work_is_not_dragged_back(self):
        """9–10 点写代码，10–12 点全是零碎小事，然后吃饭：下午回来不硬拽回早上的代码。"""
        chores = [(4, ("msedge.exe", f"网页{i} - Microsoft Edge")) for i in range(30)]   # 120 分钟，30 件不同的小事
        blocks, now = build([(60, CODE)] + chores + [(60, "idle")])
        self.assertIsNone(detect_return_event(blocks, now))

    def test_fresh_window_counts_from_leaving_not_returning(self):
        """一直写到离开，吃了 2 小时饭：新鲜度从「离开」算起，照样提醒。"""
        blocks, now = build([(40, CODE), (120, "idle")])
        self.assertEqual(detect_return_event(blocks, now).breakpoint.process, "Code.exe")

    def test_distraction_detection(self):
        def blk(p, t):
            return FocusBlock("active", p, t, 0, 600, 600)
        self.assertTrue(is_distraction(blk(*WX)))
        self.assertTrue(is_distraction(blk(*VIDEO)))
        self.assertFalse(is_distraction(blk(*EDGE)))
        self.assertFalse(is_distraction(blk(*CODE)))


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Child:
    def __init__(self, code):
        self.code, self.done = code, False

    def poll(self):
        return self.code if self.done else None


class CooldownTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.spawned, self.children = FakeClock(), [], []

    def spawn_with(self, code):
        def spawn(at):
            self.spawned.append(at)
            c = Child(code)
            self.children.append(c)
            return c
        return spawn

    def test_silent_run_does_not_eat_cooldown(self):
        hook = make_return_hook(self.spawn_with(EXIT_SILENT), cooldown=900, clock=self.clock)
        hook(1.0)
        self.children[-1].done = True                      # 这次判断完没出声
        self.clock.t = 300                                 # 5 分钟后又离开再回来
        hook(2.0)
        self.assertEqual(self.spawned, [1.0, 2.0])

    def test_spoken_run_starts_cooldown(self):
        hook = make_return_hook(self.spawn_with(EXIT_SPOKE), cooldown=900, clock=self.clock)
        hook(1.0)
        self.children[-1].done = True
        self.clock.t = 300
        hook(2.0)
        self.clock.t = 1000
        hook(3.0)
        self.assertEqual(self.spawned, [1.0, 3.0])

    def test_crashed_run_does_not_eat_cooldown(self):
        hook = make_return_hook(self.spawn_with(1), cooldown=900, clock=self.clock)
        hook(1.0)
        self.children[-1].done = True
        self.clock.t = 300
        hook(2.0)
        self.assertEqual(len(self.spawned), 2)

    def test_never_waits_on_running_child(self):
        hook = make_return_hook(self.spawn_with(EXIT_SPOKE), cooldown=900, clock=self.clock)
        hook(1.0)
        self.clock.t = 2000
        hook(2.0)                                          # 还在说话：直接跳过，不等待
        self.assertEqual(self.spawned, [1.0])


if __name__ == "__main__":
    unittest.main()
