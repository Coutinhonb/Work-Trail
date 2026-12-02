"""
窗口标题清洗规则：把标题里「会自己跳动、但不代表工作内容变化」的部分洗掉。

例：
    "(3) 收件箱 - Gmail"            -> "收件箱 - Gmail"
    "12:03 / 45:10 某教程 - 播放器"  -> "某教程 - 播放器"
    "● tracker.py - 项目 - VS Code"  -> "tracker.py - 项目 - VS Code"
    "45% 正在下载 - 浏览器"          -> "正在下载 - 浏览器"

想新增规则：往 VOLATILE_PATTERNS 里加一行正则即可，然后跑
    python -m unittest discover tests
确认没有误伤。
"""

from __future__ import annotations

import re

# 每条规则：(说明, 正则)。命中的部分会被替换成空格，最后统一整理。
VOLATILE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("未读数/计数，如 (3) [12] 【99+】（5）",
     re.compile(r"[\(\[【（]\s*\d+\+?\s*[\)\]】）]")),
    ("未读文字，如 3条新消息、5 unread、2 new messages",
     re.compile(r"\d+\+?\s*(条|个)?\s*(新消息|未读消息|未读|unread|new messages?|notifications?)",
                re.IGNORECASE)),
    ("播放进度，如 12:03 / 45:10",
     re.compile(r"\d{1,2}:\d{2}(:\d{2})?\s*/\s*\d{1,2}:\d{2}(:\d{2})?")),
    ("单独的时间点，如 01:23:45、12:03",
     re.compile(r"(?<![\d:])\d{1,2}:\d{2}(:\d{2})?(?![\d:])")),
    ("百分比进度，如 45%、99.5 %",
     re.compile(r"\d{1,3}(\.\d+)?\s*%")),
    ("浏览器标签组后缀，如 和另外 3 个页面、and 2 more pages",
     re.compile(r"(和另外\s*\d+\s*个页面|and\s+\d+\s+more\s+pages?)", re.IGNORECASE)),
    ("状态符号：未保存●、播放▶、暂停⏸、提醒红点等",
     re.compile(r"[●•○◉◆◇★☆▶►⏵⏸⏯⏹🔴🟢🔵🔔🔊🔇]")),
    ("开头的未保存星号，如 *笔记.txt",
     re.compile(r"^\s*\*")),
]

# 清洗后首尾残留的分隔符
_EDGE_JUNK = " \t-–—|·:：,，"
_MULTI_SPACE = re.compile(r"\s{2,}")
# 规则洗掉内容后留下的空括号，如 "工作群 (12 unread)" -> "工作群 ( )"
_EMPTY_BRACKETS = re.compile(r"[\(\[【（]\s*[\)\]】）]")
# 清洗后中间残留的连续分隔符，如 "收件箱 -  - Gmail"
_DUP_SEP = re.compile(r"(\s[-–—|·]\s*){2,}")


def clean_title(title: str) -> str:
    """返回洗掉动态内容后的「核心标题」。洗空了就退回原标题（去首尾空白）。"""
    if not title:
        return ""
    text = title
    for _desc, pattern in VOLATILE_PATTERNS:
        text = pattern.sub(" ", text)
    text = _EMPTY_BRACKETS.sub(" ", text)
    text = _DUP_SEP.sub(" - ", text)
    text = _MULTI_SPACE.sub(" ", text).strip(_EDGE_JUNK)
    return text or title.strip()


# ---------------------------------------------------------------------------
# 隐私脱敏（2026-12-03）：命中的窗口，原始标题和核心标题都不落盘，只留进程名和时长
# ---------------------------------------------------------------------------
REDACTED = "[隐私窗口]"
REDACT_ENV = "WORKTRAIL_REDACT_KEYWORDS"
# 浏览器无痕/隐私窗口的标题标记（小写匹配）。
# 能识别：Edge「[InPrivate]」、Firefox「Private Browsing / 隐私浏览」、部分国产浏览器「无痕 / 隐身」。
# 识别不了：Chrome 的无痕窗口标题和普通窗口一模一样 —— 需要的话把关键词加进 WORKTRAIL_REDACT_KEYWORDS。
PRIVATE_MARKERS = ("[inprivate]", "inprivate", "private browsing", "隐私浏览", "无痕", "incognito", "隐身窗口")

_user_keywords: tuple[str, ...] | None = None


def redact_keywords() -> tuple[str, ...]:
    """用户自定义的敏感词（.env 里 WORKTRAIL_REDACT_KEYWORDS=密码,银行,保密代号），读一次缓存起来。"""
    global _user_keywords
    if _user_keywords is None:
        import os
        try:
            from llm import load_env
            load_env()
        except Exception:  # noqa: BLE001
            pass
        raw = os.environ.get(REDACT_ENV, "")
        _user_keywords = tuple(k.strip().lower() for k in raw.replace("，", ",").split(",") if k.strip())
    return _user_keywords


def is_private(title: str, extra: tuple[str, ...] | None = None) -> bool:
    """无痕窗口，或命中了用户的敏感词。"""
    if not title:
        return False
    low = title.lower()
    words = PRIVATE_MARKERS + (redact_keywords() if extra is None else extra)
    return any(w in low for w in words)
