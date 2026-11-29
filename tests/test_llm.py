"""llm.py 测试：用假的网络响应覆盖成功/各种失败路径，不会真正联网。"""
import io
import json
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm  # noqa: E402
from llm import LLMUnavailable, chat_json  # noqa: E402


def fake_response(content, finish="stop", model="deepseek-flash"):
    body = {"model": model, "choices": [{"message": {"content": content}, "finish_reason": finish}]}
    resp = io.BytesIO(json.dumps(body).encode("utf-8"))
    resp.__enter__ = lambda s=resp: s
    resp.__exit__ = lambda *a: None
    return resp


class ChatJsonTest(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_success_and_request_shape(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=fake_response('{"action": "remind", "message": "接着写"}')) as m:
            result = chat_json("返回 json", "ping")
        self.assertEqual(result["message"], "接着写")
        self.assertEqual(result["_model"], "deepseek-flash")
        req = m.call_args[0][0]
        body = json.loads(req.data)
        self.assertEqual(req.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-test")
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["response_format"], {"type": "json_object"})

    def test_custom_base_url(self):
        os.environ["DEEPSEEK_BASE_URL"] = "https://example.invalid/"
        with mock.patch("urllib.request.urlopen", return_value=fake_response('{"a": 1}')) as m:
            chat_json("json", "x")
        self.assertEqual(m.call_args[0][0].full_url, "https://example.invalid/chat/completions")

    def test_missing_key(self):
        del os.environ["DEEPSEEK_API_KEY"]
        with self.assertRaises(LLMUnavailable):
            chat_json("json", "x")

    def test_failures_become_unavailable(self):
        cases = {
            "401": urllib.error.HTTPError("u", 401, "x", {}, None),
            "402": urllib.error.HTTPError("u", 402, "x", {}, None),
            "network": urllib.error.URLError("down"),
            "timeout": TimeoutError(),
        }
        for name, exc in cases.items():
            with self.subTest(name), mock.patch("urllib.request.urlopen", side_effect=exc):
                with self.assertRaises(LLMUnavailable):
                    chat_json("json", "x")

    def test_bad_content_becomes_unavailable(self):
        for name, resp in {"blank": fake_response("   "), "not json": fake_response("你好"),
                           "list": fake_response("[1, 2]"),
                           "truncated": fake_response('{"a": 1}', finish="length")}.items():
            with self.subTest(name), mock.patch("urllib.request.urlopen", return_value=resp):
                with self.assertRaises(LLMUnavailable):
                    chat_json("json", "x")


class LoadEnvTest(unittest.TestCase):
    def test_load_env_does_not_override(self):
        tmp = Path(__file__).with_name("_tmp.env")
        tmp.write_text("FOO_TEST_KEY=from_file\n# 注释\nBAR_TEST_KEY='quoted'\n", encoding="utf-8")
        try:
            with mock.patch.dict(os.environ, {"FOO_TEST_KEY": "from_env"}, clear=False):
                llm.load_env(tmp)
                self.assertEqual(os.environ["FOO_TEST_KEY"], "from_env")
                self.assertEqual(os.environ["BAR_TEST_KEY"], "quoted")
        finally:
            tmp.unlink()
            os.environ.pop("BAR_TEST_KEY", None)


if __name__ == "__main__":
    unittest.main()
