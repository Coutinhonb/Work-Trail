"""标题清洗规则测试。所有标题均为虚构数据。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from title_rules import clean_title  # noqa: E402


class CleanTitleTest(unittest.TestCase):
    def assertSameCore(self, titles):
        """一组标题清洗后应完全一致。"""
        cleaned = {clean_title(t) for t in titles}
        self.assertEqual(len(cleaned), 1, f"清洗结果不一致：{cleaned}")

    def test_unread_counters(self):
        self.assertSameCore(["收件箱 - 邮箱", "(3) 收件箱 - 邮箱", "(99+) 收件箱 - 邮箱",
                             "【12】收件箱 - 邮箱", "（5）收件箱 - 邮箱"])
        self.assertEqual(clean_title("(3) 收件箱 - 邮箱"), "收件箱 - 邮箱")

    def test_unread_words(self):
        self.assertSameCore(["工作群", "工作群 3条新消息", "工作群 (12 unread)",
                             "工作群 - 2 new messages"])

    def test_media_progress(self):
        self.assertSameCore(["00:12 / 45:10 Python 教程 第3集 - 播放器",
                             "12:59 / 45:10 Python 教程 第3集 - 播放器",
                             "1:02:03 / 1:30:00 Python 教程 第3集 - 播放器",
                             "Python 教程 第3集 - 播放器"])

    def test_percent_and_symbols(self):
        self.assertSameCore(["45% 正在下载 - 浏览器", "99.5 % 正在下载 - 浏览器", "正在下载 - 浏览器"])
        self.assertSameCore(["● notes.md - 编辑器", "notes.md - 编辑器", "*notes.md - 编辑器"])
        self.assertSameCore(["▶ 某首歌 - 音乐", "⏸ 某首歌 - 音乐"])

    def test_tab_group_suffix(self):
        self.assertSameCore(["文档中心 和另外 3 个页面 - 浏览器", "文档中心 和另外 7 个页面 - 浏览器",
                             "文档中心 and 2 more pages - 浏览器"])

    def test_real_content_change_is_kept(self):
        """核心内容真的变了，不能被洗成一样。"""
        self.assertNotEqual(clean_title("notes.md - 编辑器"), clean_title("plan.md - 编辑器"))
        self.assertNotEqual(clean_title("(3) 收件箱 - 邮箱"), clean_title("(3) 已发送 - 邮箱"))
        self.assertNotEqual(clean_title("Python 教程 第3集"), clean_title("Python 教程 第4集"))

    def test_never_empty(self):
        self.assertEqual(clean_title("(3)"), "(3)")
        self.assertEqual(clean_title(""), "")
        self.assertEqual(clean_title("12:03"), "12:03")


if __name__ == "__main__":
    unittest.main()
