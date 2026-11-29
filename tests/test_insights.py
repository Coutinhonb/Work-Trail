"""专注块聚合 / 断点识别测试。全部为虚构数据。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from insights import (Segment, build_focus_blocks, find_breakpoint,  # noqa: E402
                      render_blocks, render_recall)

T0 = 1_750_000_000.0


def timeline(*items):
    """items: (时长秒, 进程, 标题) 或 (时长秒, "idle")，首尾相接生成片段。"""
    segs, t = [], T0
    for dur, proc, *rest in items:
        state = "idle" if proc == "idle" else "active"
        segs.append(Segment(t, t + dur, state, "[空闲]" if state == "idle" else proc,
                            rest[0] if rest else ""))
        t += dur
    return segs


CODE = ("editor.exe", "report.py - 项目")
CHAT = ("chat.exe", "工作群")
WEB = ("browser.exe", "接口文档 - 浏览器")
TERM = ("terminal.exe", "终端")


class FocusBlockTest(unittest.TestCase):
    def test_short_interruptions_fold_into_block(self):
        segs = timeline((1200, *CODE), (40, *CHAT), (600, *CODE), (30, *WEB), (300, *CODE))
        blocks = build_focus_blocks(segs)
        self.assertEqual(len(blocks), 1)
        b = blocks[0]
        self.assertEqual(b.process, "editor.exe")
        self.assertEqual(b.active_sec, 2100)
        self.assertEqual(len(b.interruptions), 2)
        self.assertEqual(b.end - b.start, 2170)

    def test_short_work_with_short_interrupt(self):
        """A 60s → 微信 30s → A 60s：前后两段都很短，也要合并。"""
        blocks = build_focus_blocks(timeline((60, *CODE), (30, *CHAT), (60, *CODE)))
        self.assertEqual([(b.process, b.active_sec, len(b.interruptions)) for b in blocks],
                         [("editor.exe", 120, 1)])

    def test_no_return_means_no_merge(self):
        """A → 微信 → B：没回到 A，微信不算 A 的打断。"""
        blocks = build_focus_blocks(timeline((600, *CODE), (30, *CHAT), (600, *WEB)))
        self.assertEqual([b.process for b in blocks], ["editor.exe", "chat.exe", "browser.exe"])

    def test_long_absence_splits_block(self):
        """离开超过 2 分钟再回来，是两个专注块。"""
        blocks = build_focus_blocks(timeline((600, *CODE), (300, *CHAT), (600, *CODE)))
        self.assertEqual(len(blocks), 3)

    def test_chain_of_short_switches_back_to_work(self):
        """A → 微信 20s → 浏览器 30s → 微信 10s → A：多次小打断都折叠进 A。"""
        blocks = build_focus_blocks(timeline((600, *CODE), (20, *CHAT), (30, *WEB),
                                             (10, *CHAT), (600, *CODE)))
        self.assertEqual(len(blocks), 1)
        self.assertEqual(len(blocks[0].interruptions), 3)

    def test_total_time_conserved(self):
        segs = timeline((600, *CODE), (20, *CHAT), (400, *WEB), (5, *TERM), (90, *CHAT),
                        (700, *CODE), (30, *WEB))
        blocks = build_focus_blocks(segs)
        total = sum(b.active_sec + b.interrupted_sec for b in blocks)
        self.assertAlmostEqual(total, sum(s.duration for s in segs))


class RecallTest(unittest.TestCase):
    def scenario(self):
        # 深度写代码 35 分钟（中途回了两次微信）→ 被拉进群聊 8 分钟 → 去倒水离开 6 分钟
        # → 回来刷了会网页 → 打开终端问「我刚才在干嘛」
        return build_focus_blocks(timeline(
            (1200, *CODE), (40, *CHAT), (900, *CODE), (25, *CHAT), (300, *CODE),
            (480, *CHAT), (360, "idle"), (200, *WEB), (5, *TERM)))

    def test_breakpoint_is_the_deep_work(self):
        bp = find_breakpoint(self.scenario())
        self.assertIsNotNone(bp)
        self.assertEqual(bp.process, "editor.exe")
        self.assertEqual(len(bp.interruptions), 2)

    def test_no_breakpoint_if_already_back(self):
        blocks = build_focus_blocks(timeline((1200, *CODE), (480, *CHAT), (300, *CODE)))
        self.assertIsNone(find_breakpoint(blocks))

    def test_render_does_not_crash(self):
        text = render_recall(self.scenario())
        self.assertIn("断点", text)
        self.assertIn("report.py", text)
        self.assertIn("离开电脑", text)
        render_blocks(self.scenario())
        self.assertIn("没有记录", render_recall([]))


if __name__ == "__main__":
    if "--show" in sys.argv:
        blocks = RecallTest().scenario()
        print(render_blocks(blocks))
        print(render_recall(blocks))
    else:
        unittest.main()
