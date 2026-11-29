"""今日切片测试。全部为虚构数据，不联网。"""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import canvas  # noqa: E402
from canvas import analyze, demo_day, get_vibe, render_markdown, vibe_payload  # noqa: E402
from insights import Segment, build_focus_blocks  # noqa: E402
from llm import LLMUnavailable  # noqa: E402

DAY = datetime(2026, 11, 27)   # 周五


def report_of(segs):
    return analyze(build_focus_blocks(segs), DAY)


def seg(start_min, minutes, proc, title, state="active"):
    t0 = DAY.replace(hour=9).timestamp() + start_min * 60
    return Segment(t0, t0 + minutes * 60, state, "[空闲]" if state == "idle" else proc, title)


class DemoDayTest(unittest.TestCase):
    def setUp(self):
        self.r = report_of(demo_day(DAY))

    def test_top3_are_work_tasks(self):
        names = [t.name for t in self.r.work_tasks[:3]]
        self.assertEqual(set(names), {"insights.py", "canvas.py", "tracker.py"})

    def test_chats_grouped_into_one_task_per_app(self):
        comm = [t.name for t in self.r.tasks if t.is_comm]
        self.assertEqual(sorted(comm), ["微信沟通", "腾讯会议沟通"])

    def test_leftovers(self):
        self.assertEqual({l.task.name for l in self.r.leftovers},
                         {"11月报销单.xlsx", "llm.py", "tracker.py"})
        self.assertEqual(self.r.ongoing.name, "canvas.py")

    def test_deliberate_switch_is_not_leftover(self):
        """insights.py 之后主动去查了 15 分钟文档，属于有意切换，不算遗留。"""
        self.assertNotIn("insights.py", {l.task.name for l in self.r.leftovers})

    def test_fragmentation(self):
        self.assertEqual(self.r.most_fragmented.name, "canvas.py")
        self.assertGreater(self.r.frag_index, 0)
        afternoon = self.r.interrupter_by_period["下午"]["微信"]
        morning = self.r.interrupter_by_period["上午"]["微信"]
        self.assertGreater(afternoon, morning)

    def test_render_has_all_sections(self):
        md = render_markdown(self.r, "测试点评", "本地规则")
        for section in ("# 今日切片 · 2026-11-27 周五", "## 投入最多的 3 件事", "## 碎片化指数",
                        "## 遗留断点", "## Vibe Check", "> 测试点评"):
            self.assertIn(section, md)

    def test_payload_has_no_paths_or_clock_times(self):
        text = str(vibe_payload(self.r))
        self.assertNotIn("\\", text)
        self.assertNotIn(".exe", text)
        self.assertNotRegex(text, r"\d{1,2}:\d{2}")


class EdgeCaseTest(unittest.TestCase):
    def test_empty_day(self):
        r = report_of([])
        self.assertIn("还没有记录", render_markdown(r, "", ""))

    def test_idle_end_makes_leftover(self):
        r = report_of([seg(0, 30, "Code.exe", "a.py - VS Code"), seg(30, 60, "", "", "idle"),
                       seg(90, 20, "Code.exe", "b.py - VS Code")])
        self.assertEqual([(l.task.name, l.cut_by) for l in r.leftovers], [("a.py", "离开电脑")])

    def test_no_interruptions(self):
        r = report_of([seg(0, 60, "Code.exe", "a.py - VS Code")])
        self.assertEqual(r.frag_index, 0)
        self.assertIsNone(r.most_fragmented)
        self.assertIn("全天没有被打断", render_markdown(r, "x", "y"))


class VibeTest(unittest.TestCase):
    def setUp(self):
        self.r = report_of(demo_day(DAY))

    def test_llm_failure_falls_back(self):
        with mock.patch("canvas.chat_json", side_effect=LLMUnavailable("断网")):
            text, source = get_vibe(self.r, offline=False)
        self.assertEqual(source, "本地规则")
        self.assertIn("下午被微信打断太多", text)

    def test_bad_field_falls_back(self):
        with mock.patch("canvas.chat_json", return_value={"comment": "x"}):
            self.assertEqual(get_vibe(self.r, offline=False)[1], "本地规则")

    def test_llm_vibe_is_length_capped(self):
        with mock.patch("canvas.chat_json", return_value={"vibe": "很长" * 50, "_model": "deepseek-flash"}):
            text, source = get_vibe(self.r, offline=False)
        self.assertLessEqual(len(text), canvas.VIBE_MAX_CHARS)
        self.assertEqual(source, "deepseek-flash")


if __name__ == "__main__":
    unittest.main()
