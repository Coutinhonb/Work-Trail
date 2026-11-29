"""唤醒助理的离线逻辑测试（不联网、不需要 API Key）。全部为虚构数据。"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import assistant  # noqa: E402
from assistant import (MAX_CHARS, build_context, call_llm, detect_return_event,  # noqa: E402
                       enforce_length, offline_decide, scenario, LLMUnavailable)
from insights import Segment, build_focus_blocks  # noqa: E402

NOW = 1_750_000_000.0


class ReturnEventTest(unittest.TestCase):
    def test_meeting_scenario(self):
        ev = detect_return_event(scenario("meeting", NOW), NOW)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.breakpoint.process, "Code.exe")
        self.assertGreaterEqual(ev.away_sec, 3600)
        self.assertEqual(len(ev.breakpoint.interruptions), 2)

    def test_short_absence_stays_silent(self):
        """离开断点不到 5 分钟，不打扰。"""
        segs = [Segment(NOW - 1500, NOW - 120, "active", "Code.exe", "a.py - VS Code"),
                Segment(NOW - 120, NOW, "idle", "[空闲]", "")]
        self.assertIsNone(detect_return_event(build_focus_blocks(segs), NOW))

    def test_no_deep_work_stays_silent(self):
        segs = [Segment(NOW - 3000, NOW - 2970, "active", "chat.exe", "群"),
                Segment(NOW - 2970, NOW, "idle", "[空闲]", "")]
        self.assertIsNone(detect_return_event(build_focus_blocks(segs), NOW))

    def test_context_has_no_paths_or_timestamps(self):
        ev = detect_return_event(scenario("meeting", NOW), NOW)
        text = str(build_context(ev))
        self.assertNotIn("\\", text)
        self.assertNotIn(str(int(NOW))[:6], text)
        self.assertIn("insights.py", text)


class OfflineDecisionTest(unittest.TestCase):
    def test_clear_title_reminds_within_limit(self):
        for name in ("meeting", "lunch"):
            ev = detect_return_event(scenario(name, NOW), NOW)
            result = offline_decide(ev)
            self.assertEqual(result["action"], "remind")
            self.assertLessEqual(len(result["message"]), MAX_CHARS, result["message"])

    def test_vague_title_asks(self):
        ev = detect_return_event(scenario("vague", NOW), NOW)
        result = offline_decide(ev)
        self.assertEqual(result["action"], "ask")
        self.assertLessEqual(len(result["message"]), 20)

    def test_enforce_length(self):
        self.assertEqual(len(enforce_length("字" * 80, MAX_CHARS)), MAX_CHARS)
        self.assertEqual(enforce_length("短句\n", MAX_CHARS), "短句")
        long = "你之前在 VS Code 里写 insights.py 投入了 40 分钟，中途被项目群聊打断，建议现在继续测试 recall 功能。"
        cut = enforce_length(long, MAX_CHARS)
        self.assertLessEqual(len(cut), MAX_CHARS)
        self.assertTrue(cut.endswith("打断。"), cut)   # 在完整分句处截断，不会半个词


class LLMFallbackTest(unittest.TestCase):
    def test_missing_key_raises_unavailable(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(LLMUnavailable):
                call_llm({"x": 1})

    def test_wrong_fields_raise_unavailable(self):
        """JSON 模式只保证是 JSON：字段不对也要退回本地规则。"""
        for bad in ({"action": "shout", "message": "x"}, {"action": "remind"},
                    {"action": "ask", "message": "  "}):
            with self.subTest(bad), mock.patch("assistant.chat_json", return_value=bad):
                with self.assertRaises(LLMUnavailable):
                    call_llm({"x": 1})

    def test_valid_fields_pass(self):
        ok = {"action": "remind", "message": "接着写", "_model": "deepseek-flash"}
        with mock.patch("assistant.chat_json", return_value=ok):
            self.assertEqual(call_llm({"x": 1}), ok)


ROOT = Path(assistant.__file__).resolve().parent
# 子进程统一用 UTF-8 输出，测试结果不受终端代码页（GBK 等）影响
UTF8_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


class SilentGuaranteeTest(unittest.TestCase):
    """产品底线：纯后台、零打扰。不弹窗、不抢焦点、不等待输入。
    扫描根目录下的全部 .py 源码，新增脚本自动纳入检查。"""

    def test_no_interactive_apis_in_source(self):
        for path in sorted(ROOT.glob("*.py")):
            src = path.read_text(encoding="utf-8")
            for banned in ("tkinter", "input(", "simpledialog", "messagebox", "-topmost",
                           "MessageBox", "getpass", "msvcrt"):
                self.assertNotIn(banned, src, f"{path.name} 不允许出现交互代码：{banned}")

    def test_every_scenario_exits_without_waiting(self):
        """stdin 一直开着却永远不写入：只要脚本试图等用户输入，就会卡住并超时失败。"""
        import subprocess
        script = str(Path(assistant.__file__))
        for name in ("meeting", "lunch", "vague"):
            proc = subprocess.Popen(
                [sys.executable, script, "demo", "--scenario", name, "--offline"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=UTF8_ENV)
            try:
                out, err = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail(f"场景 {name} 在等待输入，违反零打扰原则")
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertIn("来源", out.decode("utf-8", "replace"))

    def test_canvas_exits_without_waiting(self):
        import subprocess
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "canvas.py"), "today", "--demo", "--offline"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=UTF8_ENV)
        try:
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("canvas.py 在等待输入，违反零打扰原则")
        self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
        self.assertIn("今日切片", out.decode("utf-8", "replace"))

    def test_habits_exits_without_waiting(self):
        import subprocess
        for args in (["build", "--demo", "--dry-run"], ["show", "--demo"]):
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "habits.py"), *args],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=UTF8_ENV)
            try:
                out, err = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail(f"habits.py {args} 在等待输入，违反零打扰原则")
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))

    def test_assistant_last_exits_without_waiting(self):
        import subprocess
        proc = subprocess.Popen([sys.executable, str(ROOT / "assistant.py"), "last", "-n", "1"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=UTF8_ENV)
        try:
            _, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("assistant.py last 在等待输入，违反零打扰原则")
        self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
