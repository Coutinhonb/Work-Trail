"""
分心目标识别：一个窗口是不是「沟通软件」或「视频/社交网站」，是的话叫什么名字。

画像（habits.py）按这个名字统计每个目标的「免疫力」，助理（assistant.py）据此排除断点，
分级提醒（levels.py）据此判断有没有在原地漂移。三处共用这一份名单，零依赖、纯函数。

注意：这里只列「很明确」的目标。普通网页一律不算分心 —— 很多人的主要工作就在浏览器里。
沟通软件也不一定是分心：画像会算出每个人对它的免疫力，免疫力「高」的会被自动豁免
（例如用微信对齐需求的产品经理，聊完马上就回去了）。
"""

from __future__ import annotations

import re

# 沟通/会议类软件（按进程名，不含 .exe，小写）→ 显示名
COMM_APPS = {"weixin": "微信", "wechat": "微信", "qq": "QQ", "wxwork": "企业微信",
             "dingtalk": "钉钉", "feishu": "飞书", "lark": "飞书", "teams": "Teams",
             "ms-teams": "Teams", "slack": "Slack", "wemeetapp": "腾讯会议", "zoom": "Zoom",
             "telegram": "Telegram", "discord": "Discord"}

# 视频/社交网站（按浏览器窗口标题里的关键词，小写匹配）→ 显示名
SITES = {
    "哔哩哔哩": ("哔哩哔哩", "bilibili"),
    "抖音": ("抖音", "douyin"),
    "快手": ("快手", "kuaishou"),
    "微博": ("微博", "weibo"),
    "小红书": ("小红书", "xiaohongshu"),
    "YouTube": ("youtube",),
    "爱奇艺": ("爱奇艺", "iqiyi"),
    "优酷": ("优酷", "youku"),
    "腾讯视频": ("腾讯视频",),
    "芒果TV": ("芒果tv",),
    "斗鱼": ("斗鱼",),
    "虎牙": ("虎牙",),
    "Reddit": ("reddit",),
    "Netflix": ("netflix",),
    # 2026-12-03 补全：知乎也算 —— 有人在上面查技术问题，但「免疫力高自动豁免」会保护这类人
    "知乎": ("知乎", "zhihu"),
    "虎扑": ("虎扑", "hupu"),
    "豆瓣": ("豆瓣", "douban"),
    "今日头条": ("今日头条", "toutiao"),
    "西瓜视频": ("西瓜视频", "ixigua"),
    "TikTok": ("tiktok",),
    "Instagram": ("instagram",),
    "Facebook": ("facebook",),
    "Twitch": ("twitch",),
}

# 英文通用词（2026-12-03 第三轮体检）：按子串匹配会误伤「讲 Discord 机器人的技术博客」「路径里的 / x」，
# 所以只认「标题里独立的一段」：「Home / X」「general - 团队 - Slack」「Discord | #频道」「Telegram Web」
SEGMENT_SITES = {
    "Twitter/X": ("x", "twitter"),
    # 网页版沟通工具：显示名和桌面版一致，免疫力合在一起算
    "Slack": ("slack",),
    "Discord": ("discord",),
    "Telegram": ("telegram", "telegram web"),
}
_SEGMENT_SEP = re.compile(r"\s+[-–—|·/:：]\s+|_")

# 创作类软件（进程名，不含 .exe，小写）：不看标题关键词。
# 在 VS Code 里写 bilibili_api.py、在 Word 里写「小红书投放方案.docx」是正事，不是分心。
# 注意不能反过来「只认浏览器」：爱奇艺、腾讯视频等桌面客户端也是靠标题认出来的。
CREATOR_APPS = frozenset({
    # 编辑器 / IDE
    "code", "code - insiders", "cursor", "windsurf", "trae", "zed", "devenv", "sublime_text",
    "notepad", "notepad++", "notepad3", "hbuilderx", "eclipse", "gvim", "emacs", "studio64",
    "pycharm", "pycharm64", "idea", "idea64", "webstorm64", "clion64", "goland64", "rider64",
    "phpstorm64", "datagrip64", "rustrover64", "wechatdevtools",
    # 办公 / 笔记 / 设计 / 阅读
    "winword", "excel", "powerpnt", "onenote", "wps", "et", "wpp", "wpspdf", "obsidian", "typora",
    "notion", "logseq", "xmind", "figma", "photoshop", "acrobat", "acrord32", "sumatrapdf",
    # 终端 / 文件 / 开发工具
    "windowsterminal", "cmd", "powershell", "pwsh", "conhost", "mintty", "explorer",
    "postman", "dbeaver", "navicat",
})


def target(process: str, title: str) -> str | None:
    """窗口 → 分心目标的显示名（「微信」「哔哩哔哩」）；不是分心目标返回 None。"""
    stem = process.rsplit(".", 1)[0].lower()
    if stem in COMM_APPS:
        return COMM_APPS[stem]
    if stem in CREATOR_APPS or not title:
        return None
    low = title.lower()
    for name, keywords in SITES.items():
        if any(k in low for k in keywords):
            return name
    parts = {p.strip() for p in _SEGMENT_SEP.split(low)}
    for name, keywords in SEGMENT_SITES.items():
        if parts.intersection(keywords):
            return name
    return None
