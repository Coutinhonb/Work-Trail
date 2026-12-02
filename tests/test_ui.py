"""工作台第一版（ui.py + journal.py）：安全、接口、回到断点、提醒档案、演示数据。
全部为虚构数据、临时文件，只连 127.0.0.1，不打开浏览器、不发通知、不碰真实的档案文件。"""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import assistant  # noqa: E402
import journal  # noqa: E402
import ui  # noqa: E402
from test_levels import CODE, WX, Sim  # noqa: E402
from tracker import Notifier  # noqa: E402

TOKEN = "test-token-0123456789abcdef"


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class ServerCase(unittest.TestCase):
    """起一个真的本机服务（系统分配端口），用 http.client 发请求。"""

    notifier = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.events = self.tmp / "r.jsonl"
        self.fb = self.tmp / "f.jsonl"
        journal.record({"id": "e1", "kind": "remind", "level": 2, "message": "回来收个尾",
                        "targets": ["微信"]}, self.events)
        src = ui.RealSource(self.notifier, frozenset({1, 2, 3, 4}) if self.notifier else None,
                            db_path=self.tmp / "none.db", events_path=self.events,
                            feedback_path=self.fb, recorder_running=self.notifier is not None)
        self.quiet = mock.patch("quiet.quiet_reason", return_value=None)
        self.quiet.start()
        self.server = ui.make_server(src, port=0, token=TOKEN)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.quiet.stop()

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        h = {"Host": host or f"127.0.0.1:{self.server.port}", **(headers or {})}
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return r.status, dict(r.getheaders()), payload

    def post(self, path, body, **headers):
        h = {"X-WT-Token": TOKEN, "Content-Type": "application/json"}
        h.update(headers)
        return self.req("POST", path, body, h)


class SecurityTest(ServerCase):
    def test_page_needs_token(self):
        code, _, body = self.req("GET", "/")
        self.assertEqual(code, 403)
        self.assertIn("打不开", body)
        code, headers, body = self.req("GET", f"/?t={TOKEN}")
        self.assertEqual(code, 200)
        self.assertIn("Work Trail", body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_dns_rebinding_host_is_rejected(self):
        code, _, _ = self.req("GET", f"/?t={TOKEN}", host="evil.example:80")
        self.assertEqual(code, 421)
        code, _, _ = self.req("GET", "/health", host=f"evil.example:{self.server.port}")
        self.assertEqual(code, 421)

    def test_api_needs_header_token(self):
        self.assertEqual(self.req("GET", f"/api/state?t={TOKEN}")[0], 403)       # 令牌只认请求头
        code, _, state = self.req("GET", "/api/state", headers={"X-WT-Token": TOKEN})
        self.assertEqual(code, 200)
        self.assertEqual(state["events"][0]["id"], "e1")
        self.assertFalse(state["status"]["can_control"])

    def test_cross_site_posts_are_rejected(self):
        body = {"id": "e1", "verdict": "accurate"}
        self.assertEqual(self.post("/api/feedback", body, **{"X-WT-Token": "wrong"})[0], 403)
        self.assertEqual(self.post("/api/feedback", body, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/api/feedback", body, **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.post("/api/feedback", b"x" * (ui.MAX_BODY + 1))[0], 413)
        self.assertFalse(self.fb.exists())                       # 一条都没写进去

    def test_bad_input(self):
        self.assertEqual(self.post("/api/feedback", {"id": "e1", "verdict": "随便"})[0], 400)
        self.assertEqual(self.post("/api/mute", {"minutes": -5})[0], 400)
        self.assertEqual(self.post("/api/mute", b"[1,2]")[0], 400)
        self.assertEqual(self.post("/api/nope", {})[0], 404)


class ApiTest(ServerCase):
    def test_feedback_with_work_tool(self):
        code, _, r = self.post("/api/feedback", {"id": "e1", "verdict": "wrong", "work_tools": ["微信", "不相干"]},
                               Origin=f"http://127.0.0.1:{self.server.port}")
        self.assertEqual(code, 200)
        self.assertTrue(r["ok"])
        self.assertIn("微信", r["message"])
        fb = journal.load_feedback(self.fb)["e1"]
        self.assertEqual(fb["work_tools"], ["微信"])             # 只收这条提醒真的涉及的目标
        self.assertEqual(journal.work_tool_votes(self.fb)["微信"], 1)
        state = self.req("GET", "/api/state", headers={"X-WT-Token": TOKEN})[2]
        self.assertEqual(state["events"][0]["feedback"]["verdict"], "wrong")

    def test_feedback_unknown_event(self):
        self.assertFalse(self.post("/api/feedback", {"id": "nope", "verdict": "accurate"})[2]["ok"])

    def test_mute_without_recorder(self):
        r = self.post("/api/mute", {"minutes": 30})[2]
        self.assertFalse(r["ok"])
        self.assertIn("没有在运行", r["message"])

    def test_demo_switch_never_touches_files(self):
        state = self.req("GET", "/api/state?demo=1", headers={"X-WT-Token": TOKEN})[2]
        self.assertEqual(state["mode"], "demo")
        self.assertEqual({e["kind"] for e in state["events"]}, {"remind", "blocked", "silent"})
        self.assertEqual({e["level"] for e in state["events"]}, {1, 2, 3, 4})
        self.post("/api/feedback?demo=1", {"id": "demo-1", "verdict": "annoying"})
        self.assertFalse(self.fb.exists())

    def test_health(self):
        self.assertEqual(self.req("GET", "/health")[2], {"ok": True, "app": "worktrail"})


class LiveMuteTest(ServerCase):
    clock = FakeClock()
    notifier = Notifier(900, clock=clock)

    def test_mute_and_unmute(self):
        r = self.post("/api/mute", {"minutes": 30})[2]
        self.assertTrue(r["ok"])
        self.assertTrue(self.notifier.blocked())
        st = self.req("GET", "/api/state", headers={"X-WT-Token": TOKEN})[2]["status"]
        self.assertTrue(st["running"])
        self.assertTrue(st["can_control"])
        self.assertIsNotNone(st["mute_until"])
        self.assertTrue(self.post("/api/mute", {"off": True})[2]["ok"])
        self.assertFalse(self.notifier.blocked())
        self.assertTrue(self.post("/api/mute", {"tonight": True})[2]["ok"])
        self.assertGreater(self.notifier.status()["mute_left"], 0)
        self.notifier.unmute()


class FocusTest(unittest.TestCase):
    WINS = [(11, "Code.exe", "insights.py - demo-proj - Visual Studio Code"),
            (12, "Code.exe", "utils.py - demo-proj - Visual Studio Code"),
            (13, "msedge.exe", "sqlite3 文档 - Microsoft Edge")]

    def test_exact_window_is_brought_back(self):
        front = mock.Mock(return_value=True)
        r = ui.focus_breakpoint(*CODE, windows=self.WINS, front=front)
        self.assertTrue(r["ok"])
        front.assert_called_once_with(11)

    def test_same_file_other_project_title(self):
        front = mock.Mock(return_value=True)
        ui.focus_breakpoint("Code.exe", "insights.py - 改名后的项目 - Visual Studio Code", windows=self.WINS, front=front)
        front.assert_called_once_with(11)

    def test_blocked_by_windows(self):
        r = ui.focus_breakpoint(*CODE, windows=self.WINS, front=lambda h: False)
        self.assertFalse(r["ok"])
        self.assertIn("任务栏", r["message"])

    def test_window_closed_but_app_open(self):
        r = ui.focus_breakpoint("Code.exe", "old.py - demo-proj - Visual Studio Code", windows=self.WINS)
        self.assertIn("还开着", r["message"])
        self.assertIn("old.py", r["message"])

    def test_window_closed(self):
        r = ui.focus_breakpoint("WINWORD.EXE", "周报.docx - Word", windows=self.WINS)
        self.assertFalse(r["ok"])
        self.assertIn("窗口已关闭", r["message"])
        self.assertIn("周报.docx", r["message"])

    def test_private_window(self):
        r = ui.focus_breakpoint("msedge.exe", "[隐私窗口]", windows=self.WINS)
        self.assertIn("隐私窗口", r["message"])


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_record_load_and_feedback(self):
        p, f = self.tmp / "e.jsonl", self.tmp / "f.jsonl"
        a = journal.record({"kind": "remind", "level": 1, "message": "a", "related": []}, p)
        journal.record({"kind": "silent", "level": 4, "message": "b", "at": a["at"] + 5}, p)
        with p.open("a", encoding="utf-8") as fh:
            fh.write('{"半行')                                       # 断电留下的半行
        events = journal.load_events(path=p)
        self.assertEqual([e["message"] for e in events], ["b", "a"])
        self.assertNotIn("related", events[1])                       # 空字段不落盘
        journal.record_feedback(a["id"], "accurate", path=f)
        journal.record_feedback(a["id"], "annoying", path=f)
        self.assertEqual(journal.load_feedback(f)[a["id"]]["verdict"], "annoying")   # 以最后一次为准
        with self.assertRaises(ValueError):
            journal.record_feedback(a["id"], "乱写", path=f)

    def test_size_cap(self):
        p = self.tmp / "big.jsonl"
        with mock.patch.object(journal, "MAX_BYTES", 2000):
            for i in range(100):
                journal.record({"kind": "remind", "message": f"第{i}条" * 3}, p)
        self.assertLess(p.stat().st_size, 2100)
        self.assertIn("第99条", p.read_text(encoding="utf-8"))

    def test_ui_link(self):
        state, token = self.tmp / "ui.json", self.tmp / "ui.token"
        with mock.patch.object(journal, "UI_STATE_PATH", state), mock.patch.object(journal, "TOKEN_PATH", token):
            self.assertIsNone(journal.ui_link("e=1"))
            state.write_text('{"port": 47321, "pid": 1}', encoding="utf-8")
            token.write_text("abc", encoding="utf-8")
            self.assertEqual(journal.ui_link("e=1"), "http://127.0.0.1:47321/?t=abc#e=1")

    def test_token_is_created_once(self):
        path = self.tmp / "ui.token"
        t1 = ui.load_token(path)
        self.assertGreaterEqual(len(t1), 20)
        self.assertEqual(ui.load_token(path), t1)


class EventSourcesTest(unittest.TestCase):
    """各级提醒都把结构化事件写进档案（写在测试自己的临时文件里）。"""

    def test_nudge_writes_event_next_to_log(self):
        tmp = Path(tempfile.mkdtemp())
        p = {"level": 2, "task": CODE[1], "process": CODE[0], "task_min": 20, "drift_min": 16,
             "where": [["哔哩哔哩", 14]], "path": "14:15 离开「insights.py」 → 哔哩哔哩 14 分钟",
             "related": [{"process": "msedge.exe", "app": "Edge", "title": "文档", "minutes": 6}]}
        with mock.patch.object(assistant, "journal") as j:
            j.record.side_effect = lambda e, path: {**e, "id": "x1"}
            j.ui_link.return_value = "http://127.0.0.1:1/?t=k#e=x1"
            with mock.patch.object(assistant, "notify_toast") as toast:
                assistant.nudge(p, offline=True, notify=True, log_path=tmp / "r.log")
        event, path = j.record.call_args.args
        self.assertEqual(path, tmp / "r.jsonl")
        self.assertEqual(event["level"], 2)
        self.assertIn("滑走了 16 分钟", event["why"])
        self.assertEqual(event["targets"], ["哔哩哔哩"])
        self.assertEqual(event["breakpoint"]["app"], "VS Code")
        self.assertEqual(toast.call_args.kwargs["url"], "http://127.0.0.1:1/?t=k#e=x1")

    def test_quiet_block_is_recorded_once(self):
        events = []
        n = Notifier(900, clock=FakeClock(), quiet_fn=lambda: "正在开会：腾讯会议正在使用麦克风",
                     event_fn=events.append)
        self.assertFalse(n.spawn(lambda: None, {"level": 2, "targets": ["微信"]}))
        self.assertFalse(n.spawn(lambda: None, {"level": 2}))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "blocked")
        self.assertEqual(events[0]["level"], 2)
        self.assertIn("腾讯会议", events[0]["why"])

    def test_l4_silent_retreat_is_recorded(self):
        s = Sim()
        events = []
        s.g.event_fn = events.append
        s.run([(20, CODE), (40, WX)])
        self.assertEqual([e["kind"] for e in events], ["silent"])
        self.assertEqual(events[0]["level"], 4)
        self.assertIn("insights.py", events[0]["why"])

    def test_chat_titles_are_not_kept(self):
        from insights import FocusBlock
        info = assistant.window_info(FocusBlock("active", "Weixin.exe", "张三", 0, 600, 600))
        self.assertEqual(info["title"], "（聊天窗口）")
        self.assertEqual(info["app"], "微信")

    def test_toast_carries_link_only_when_given(self):
        with mock.patch.object(assistant.subprocess, "run") as run, mock.patch.object(assistant.os, "name", "nt"):
            run.return_value.returncode = 0
            assistant.notify_toast("t", "b", url="http://127.0.0.1:1/?t=k")
            self.assertEqual(run.call_args.kwargs["env"]["WT_TOAST_URL"], "http://127.0.0.1:1/?t=k")
            assistant.notify_toast("t", "b")
            self.assertEqual(run.call_args.kwargs["env"]["WT_TOAST_URL"], "")
        self.assertIn('activationType="protocol"', assistant.TOAST_PS)


class StandaloneTest(unittest.TestCase):
    def test_exits_when_idle_and_reports_missing_ui(self):
        with mock.patch.object(ui, "webbrowser") as wb, mock.patch("builtins.print"):
            ui.serve_standalone(demo=True, open_browser=False, idle_exit=0.2)
        wb.open.assert_not_called()
        with mock.patch.object(journal, "UI_STATE_PATH", Path(tempfile.mkdtemp()) / "none.json"):
            self.assertIsNone(ui.running_url())


class ShortcutTest(unittest.TestCase):
    def test_non_ascii_paths_are_written_by_shell_link(self):
        """WScript.Shell 保存时会把中文路径变成「?」：路径必须经 Shell.Application 写入，并读回核对。"""
        import tracker
        ps = tracker.SHORTCUT_PS
        self.assertIn("Shell.Application", ps)
        for field in ("$link.Path = $env:WT_EXE", "$link.Arguments = $env:WT_ARGS",
                      "$link.WorkingDirectory = $env:WT_DIR"):
            self.assertIn(field, ps)
        self.assertNotIn("$s.WorkingDirectory", ps)
        self.assertIn("Test-Path -LiteralPath $check.WorkingDirectory", ps)


if __name__ == "__main__":
    unittest.main()
