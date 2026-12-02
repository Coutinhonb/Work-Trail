"""
防社死护栏：真要发通知的那一刻，先看一眼「现在适不适合出声」。

拦截的情况（任意一条成立就不出声）：
  1. 系统自己说「现在别打扰」：全屏游戏、全屏视频、PPT 放映、演示模式、系统勿扰时段
     （shell32.SHQueryUserNotificationState，系统自带 API）；
  2. 麦克风或摄像头正在被占用 —— 也就是正在开会或通话。腾讯会议、Zoom、Teams、飞书、钉钉、
     微信语音、网页版会议统统有效；共享屏幕时会议窗口就算退到了后台，麦克风通常也还开着。
     数据来自 Windows「隐私 → 麦克风/摄像头」页面背后的注册表记录（只读，标准库 winreg）；
  3. 前台窗口就是专用会议软件（腾讯会议 / VooV / Zoom 及其共享窗口）。

为什么不是「只要开着会议软件就拦」：Teams、飞书、钉钉同时也是聊天软件，很多人整天挂着，
那样他们就永远收不到提醒了。所以只看「正在开会」的信号，不看「软件开着」。

只在真要出声时调用一次（几毫秒），不进每秒的主循环。检测本身出任何错都当作「可以出声」，
绝不因为某台电脑上 API 不可用就让提醒永久哑火。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import winreg
from pathlib import Path

QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_REASONS = {
    1: "没有用户登录（锁屏 / 切换用户中）",
    2: "全屏程序运行中（视频、PPT 放映等）",
    3: "全屏游戏运行中",
    4: "演示模式",
    6: "系统勿扰时段",
    7: "全屏应用运行中",
}
# 专用会议软件（进程名，不含 .exe，小写）。不含 Teams / 飞书 / 钉钉：它们也是聊天软件，靠麦克风信号识别开会
MEETING_APPS = {"wemeetapp": "腾讯会议", "voovmeeting": "VooV Meeting", "zoom": "Zoom",
                "cpthost": "Zoom 屏幕共享"}
CAPABILITY_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"
DEVICES = {"microphone": "麦克风", "webcam": "摄像头"}


def fullscreen_reason() -> str | None:
    state = ctypes.c_int(0)
    if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) != 0:
        return None
    return QUNS_REASONS.get(state.value) if state.value != QUNS_ACCEPTS_NOTIFICATIONS else None


def _app_label(subkey: str) -> str:
    """注册表子键 → 好认的名字。「C:#Program Files#...#wemeetapp.exe」→「wemeetapp」。"""
    if "#" not in subkey:                       # 应用商店应用：「Microsoft.WindowsSoundRecorder_8wekyb…」
        return subkey.split("_", 1)[0]
    return Path(subkey.rsplit("#", 1)[-1]).stem or subkey


def media_in_use() -> str | None:
    """有程序正在用麦克风/摄像头 → 「麦克风正在被 wemeetapp 使用」。"""
    for dev, label in DEVICES.items():
        for sub in ("", "\\NonPackaged"):
            try:
                root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{CAPABILITY_KEY}\\{dev}{sub}")
            except OSError:
                continue
            with root:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(root, i)
                    except OSError:
                        break
                    i += 1
                    if name == "NonPackaged":
                        continue
                    try:
                        with winreg.OpenKey(root, name) as k:
                            start = winreg.QueryValueEx(k, "LastUsedTimeStart")[0]
                            stop = winreg.QueryValueEx(k, "LastUsedTimeStop")[0]
                    except OSError:
                        continue
                    if start and not stop:
                        return f"{label}正在被 {_app_label(name)} 使用（开会/通话中）"
    return None


def foreground_meeting() -> str | None:
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.GetForegroundWindow.restype = wt.HWND
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    kernel32.OpenProcess.restype = wt.HANDLE
    h = kernel32.OpenProcess(0x1000, False, pid.value)
    if not h:
        return None
    try:
        buf, size = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
        if not kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return None
    finally:
        kernel32.CloseHandle(h)
    app = MEETING_APPS.get(Path(buf.value).stem.lower())
    return f"前台是{app}" if app else None


def quiet_reason() -> str | None:
    """现在不适合出声的原因；可以出声返回 None。任何检测出错都当作可以出声。"""
    for check in (fullscreen_reason, media_in_use, foreground_meeting):
        try:
            reason = check()
        except Exception:  # noqa: BLE001
            reason = None
        if reason:
            return reason
    return None
