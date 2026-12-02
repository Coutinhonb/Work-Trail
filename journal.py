"""
提醒档案：每条提醒（出声的、被防社死拦下的、L4 无声退下的）存一行结构化 JSON，供工作台「读档台」和
「往期提醒」使用；用户在工作台上点的反馈（准 / 不准 / 打扰我了）也存在这里。

    reminders.jsonl   一行一条提醒事件（含窗口标题，和 timeline.db 同级隐私，已被 .gitignore 忽略）
    feedback.jsonl    一行一条反馈（同上）

纯标准库、纯文件追加，不依赖其他模块（tracker / assistant / levels / ui 都导入它，不能反过来导入它们）。
文本日志 reminders.log 照旧保留（python assistant.py last 用它）。

事件字段（缺了的字段工作台会自动跳过）：
    id        唯一编号                         at       Unix 秒
    kind      remind（发出了）/ blocked（防社死拦下）/ silent（没发通知：L4 无声退下、冷却中熔断）
    level     1–4                              title    通知标题
    message   提醒原文                          source   措辞来源：deepseek-flash / 本地规则
    why       一句大白话：为什么这时候提醒        path     打断路径：「14:15 离开 VS Code → 微信 9 分钟 → 离开电脑」
    breakpoint {process, app, title, minutes, end}   断点（「回到断点」按钮用 process + title 找窗口）
    related   [{process, app, title, minutes}]       同一段工作里的其他窗口
    targets   ["微信", ...]                           这次涉及的分心目标（反馈「这是我的工作工具」用）
    guard     ["黄金时段", ...]                       L1 护卫模式的理由
"""

from __future__ import annotations

import json
import secrets
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVENTS_PATH = HERE / "reminders.jsonl"
FEEDBACK_PATH = HERE / "feedback.jsonl"
MAX_BYTES = 1_000_000            # 超过 1 MB 只留后一半，长期运行不会无限增长

LEVEL_NAMES = {1: "回归唤醒", 2: "防漂提醒", 3: "心流护卫", 4: "专注熔断"}
VERDICTS = {"accurate": "准", "wrong": "不准", "annoying": "打扰我了"}


def new_id(at: float | None = None) -> str:
    return f"{datetime.fromtimestamp(at or time.time()):%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def _append(path: Path, obj: dict) -> None:
    """追加一行；出任何错都静默（档案只是锦上添花，绝不能影响提醒本身）。"""
    try:
        path = Path(path)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        if path.stat().st_size > MAX_BYTES:
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text("\n".join(lines[len(lines) // 2:]) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _read(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue                    # 写到一半断电留下的半行：跳过
        if isinstance(obj, dict):
            out.append(obj)
    return out


def record(event: dict, path: Path = EVENTS_PATH) -> dict:
    """记一条提醒事件，自动补 id / at，返回补全后的事件。"""
    event = {k: v for k, v in event.items() if v not in (None, "", [], {})}
    event.setdefault("at", time.time())
    event.setdefault("id", new_id(event["at"]))
    _append(path, event)
    return event


def load_events(limit: int = 200, path: Path = EVENTS_PATH) -> list[dict]:
    """最近的事件，由新到旧。"""
    events = [e for e in _read(path) if "id" in e and isinstance(e.get("at"), (int, float))]
    events.sort(key=lambda e: e["at"], reverse=True)
    return events[:limit]


def record_feedback(event_id: str, verdict: str, event: dict | None = None,
                    work_tools: list[str] | None = None, path: Path = FEEDBACK_PATH) -> dict:
    """记一条反馈。同一条提醒可以改主意，读取时以最后一次为准。
    work_tools：用户在「不准」后面勾的「X 其实是我的工作工具」—— 第二版画像面板据此建议锁定为生产工具。"""
    if verdict not in VERDICTS:
        raise ValueError(f"未知的反馈：{verdict}")
    fb = {"id": event_id, "at": time.time(), "verdict": verdict}
    if event:
        fb["level"] = event.get("level")
        fb["kind"] = event.get("kind")
        fb["targets"] = event.get("targets") or []
    if work_tools:
        fb["work_tools"] = sorted({str(x) for x in work_tools})
    _append(path, fb)
    return fb


def load_feedback(path: Path = FEEDBACK_PATH) -> dict[str, dict]:
    """事件 id → 最后一次反馈。"""
    out: dict[str, dict] = {}
    for fb in _read(path):
        if "id" in fb:
            out[fb["id"]] = fb
    return out


def work_tool_votes(path: Path = FEEDBACK_PATH) -> Counter:
    """每个分心目标被用户标成「工作工具」的次数（第二版画像面板 / 一键锁定用）。"""
    votes: Counter = Counter()
    for fb in load_feedback(path).values():
        votes.update(fb.get("work_tools") or [])
    return votes


# ---------------------------------------------------------------------------
# 工作台地址（ui.py 写，通知按钮读）
# ---------------------------------------------------------------------------
UI_STATE_PATH = HERE / "ui.json"      # 记录器里的工作台在哪个端口：{"port": 47321, "pid": 1234}
TOKEN_PATH = HERE / "ui.token"        # 本机访问令牌：第一次运行时生成，之后不变（书签和快捷方式一直有效）


def ui_link(fragment: str = "") -> str | None:
    """工作台的完整地址（带令牌）。记录器没开工作台时返回 None：通知就不带「查看上下文」按钮。"""
    try:
        port = int(json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))["port"])
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return None
    if not token:
        return None
    return f"http://127.0.0.1:{port}/?t={token}" + (f"#{fragment}" if fragment else "")
