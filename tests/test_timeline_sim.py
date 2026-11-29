"""
用假数据 + 假时钟驱动真实的 Tracker，验证时间线不会被动态标题切碎。
所有窗口/标题均为虚构数据，数据库使用内存库，不会写到磁盘。

单独运行可打印模拟时间线：
    python tests/test_timeline_sim.py --show
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tracker import Snapshot, Tracker, open_db  # noqa: E402

T0 = 1_750_000_000.0


def act(proc: str, title: str) -> Snapshot:
    return Snapshot("active", proc, f"C:\\fake\\{proc}", title, 100)


def build_script() -> list[Snapshot]:
    """每个元素代表 1 秒钟时的前台窗口。总长 240 秒。"""
    s: list[Snapshot] = []
    # 0-59s：看视频，标题里的播放进度每秒都在变
    for i in range(60):
        s.append(act("player.exe", f"{i // 60:02d}:{i % 60:02d} / 45:10 Python 教程 第3集 - 播放器"))
    # 60-119s：看邮箱，未读数不停跳；第 90 秒 Alt+Tab 闪过资源管理器 1 秒
    for i in range(60):
        if i == 30:
            s.append(act("explorer.exe", "下载 - 文件资源管理器"))
        else:
            s.append(act("browser.exe", f"({i // 3}) 收件箱 - 邮箱 和另外 {i % 4 + 1} 个页面 - 浏览器"))
    # 120-149s：聊天软件标题在「聊天」和「你有新消息」之间闪烁
    for i in range(30):
        s.append(act("chat.exe", "聊天" if i % 2 == 0 else "你有新消息"))
    # 150-179s：编辑 notes.md，「未保存●」标记反复出现/消失
    for i in range(30):
        s.append(act("editor.exe", ("● " if i % 3 else "") + "notes.md - 编辑器"))
    # 180-239s：真正换了一个文件 plan.md（核心内容变化，应该另起一段）
    for i in range(60):
        s.append(act("editor.exe", f"{'● ' if i % 5 == 0 else ''}plan.md - 编辑器"))
    return s


def simulate(script: list[Snapshot]):
    conn = open_db(":memory:")
    clock = {"t": T0}
    feed = iter(script)
    tracker = Tracker(conn, 1.0, 300, verbose=False,
                      snapshot_fn=lambda _idle: next(feed), clock=lambda: clock["t"])
    for _ in script:
        tracker.tick()
        clock["t"] += 1.0
    tracker.finish()
    rows = conn.execute(
        "SELECT start_ts - ?, end_ts - start_ts, process_name, title_key, window_title "
        "FROM activities ORDER BY start_ts", (T0,)).fetchall()
    return conn, rows


class TimelineSimTest(unittest.TestCase):
    def setUp(self):
        self.script = build_script()
        self.conn, self.rows = simulate(self.script)

    def tearDown(self):
        self.conn.close()

    def test_raw_titles_would_fragment(self):
        """对照组：如果按原始标题切分，会有上百段碎片。"""
        changes = sum(1 for a, b in zip(self.script, self.script[1:])
                      if a.window_title != b.window_title)
        self.assertGreater(changes, 150)

    def test_segments_are_continuous(self):
        got = [(round(start), round(dur), proc, title) for start, dur, proc, title, _ in self.rows]
        self.assertEqual(got, [
            (0, 60, "player.exe", "Python 教程 第3集 - 播放器"),
            (60, 60, "browser.exe", "收件箱 - 邮箱 - 浏览器"),
            (120, 30, "chat.exe", "聊天"),
            (150, 30, "editor.exe", "notes.md - 编辑器"),
            (180, 60, "editor.exe", "plan.md - 编辑器"),
        ])

    def test_no_tiny_fragments(self):
        self.assertTrue(all(dur >= 5 for _, dur, *_ in self.rows))

    def test_total_time_preserved(self):
        self.assertAlmostEqual(sum(dur for _, dur, *_ in self.rows), len(self.script), delta=1)

    def test_switch_to_app_with_scrolling_title(self):
        """切到一个标题一直在滚动的软件，也要能正常确认切换，不能一直算在上一个软件头上。"""
        script = [act("editor.exe", "notes.md - 编辑器")] * 10
        # 注意：跑马灯文本里不放空格/横线等分隔符，否则首尾修剪会让相邻几帧洗成同一标题
        marquee = "正在播放一首很长很长的歌名作者某某某。"
        script += [act("music.exe", marquee[i:] + marquee[:i]) for i in range(20)]
        conn, rows = simulate(script)
        conn.close()
        self.assertEqual([(round(s), p) for s, _, p, *_ in rows],
                         [(0, "editor.exe"), (10, "music.exe")])

    def test_sleep_gap_still_detected(self):
        """电脑真的睡眠了（两次轮询间隔 60 秒），睡眠时间不能算进窗口停留时长。"""
        conn = open_db(":memory:")
        times = iter([T0 + i for i in range(10)] + [T0 + 70 + i for i in range(10)])
        now = {"t": T0}

        def clock():
            return now["t"]

        tracker = Tracker(conn, 1.0, 300, False,
                          snapshot_fn=lambda _i: act("editor.exe", "notes.md - 编辑器"), clock=clock)
        for t in times:
            now["t"] = t
            tracker.tick()
        tracker.finish()
        rows = conn.execute("SELECT start_ts - ?, end_ts - ? FROM activities", (T0, T0)).fetchall()
        conn.close()
        self.assertEqual([(round(a), round(b)) for a, b in rows], [(0, 9), (70, 79)])


if __name__ == "__main__":
    if "--show" in sys.argv:
        conn, rows = simulate(build_script())
        print(f"模拟 240 秒、原始标题变化 {sum(1 for a, b in zip(build_script(), build_script()[1:]) if a.window_title != b.window_title)} 次 → 落库 {len(rows)} 段：")
        for start, dur, proc, title, raw in rows:
            print(f"  +{start:5.0f}s  {dur:5.0f}s  {proc:<12} {title}    (原始：{raw})")
    else:
        unittest.main()
