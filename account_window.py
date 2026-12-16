"""Live views of the user's messenger windows and their existing local panels."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import PureWindowsPath
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


NAMES = {"wechat": "微信", "qq": "QQ"}
EXECUTABLES = {"wechat": {"wechat.exe", "weixin.exe"}, "qq": {"qq.exe"}}
TITLES = {"wechat": {"微信", "wechat", "weixin", "微信登录"}, "qq": {"qq", "腾讯qq"}}


def desktop_windows(platform):
    if platform not in NAMES:
        raise ValueError("请选择 QQ 或微信。")
    if os.name != "nt":
        return []
    user, kernel = ctypes.windll.user32, ctypes.windll.kernel32
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                                                  wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    found = []

    @callback
    def collect(hwnd, _):
        hwnd_arg = wintypes.HWND(hwnd)
        if not user.IsWindowVisible(hwnd_arg) or user.GetWindow(hwnd_arg, 4):
            return True
        title = ctypes.create_unicode_buffer(256)
        user.GetWindowTextW(hwnd_arg, title, len(title))
        if title.value.casefold() not in TITLES[platform]:
            return True
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd_arg, ctypes.byref(pid))
        proc = kernel.OpenProcess(0x1000, False, pid.value)
        if not proc:
            return True
        try:
            size = wintypes.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if not kernel.QueryFullProcessImageNameW(proc, 0, path, ctypes.byref(size)):
                return True
            if PureWindowsPath(path.value).name.casefold() not in EXECUTABLES[platform]:
                return True
        finally:
            kernel.CloseHandle(proc)
        rect = wintypes.RECT()
        user.GetWindowRect(hwnd_arg, ctypes.byref(rect))
        found.append((max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top),
                      hwnd, pid.value, bool(user.IsIconic(hwnd_arg))))
        return True

    user.EnumWindows(collect, 0)
    result = []
    for index, (_, hwnd, pid, minimized) in enumerate(sorted(found, reverse=True), 1):
        label = NAMES[platform] + ("主窗口" if index == 1 else f"窗口 {index}")
        result.append({"id": f"desktop-{pid}-{hwnd}", "kind": "desktop", "label": label,
                       "minimized": minimized})
    return result


def panel_address(platform, status):
    raw = status.get("isolation_panel_url") or status.get("panel_url") or ""
    url = urlsplit(raw)
    if (platform not in NAMES or url.scheme not in ("http", "https") or
            url.hostname not in ("127.0.0.1", "localhost", "::1") or url.username or url.password):
        return None
    return f"{url.scheme}://{url.netloc}"


def window_sources(platform, status):
    windows = desktop_windows(platform)
    active = status.get("isolated_qq_running") if platform == "qq" else status.get("isolated_wechat_running")
    if active and status.get("isolation_mode") and panel_address(platform, status):
        isolated = {"id": "panel", "kind": "panel", "label": NAMES[platform] + "隔离窗口",
                    "minimized": False}
        if platform == "qq":
            windows.insert(0, isolated)
        else:
            windows.append(isolated)
    return windows


def local_panel(platform, status, action, coords=None):
    origin = panel_address(platform, status)
    if not origin or not any(w["id"] == "panel" for w in window_sources(platform, status)):
        raise ValueError("客户端窗口已关闭，请刷新连接。")
    prefix = "/api/desktop/" if platform == "wechat" else "/"
    payload = None if coords is None else json.dumps(coords).encode()
    req = Request(origin + prefix + action, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as response:
            if action == "screenshot":
                if response.headers.get_content_type() != "image/png":
                    raise ValueError("客户端面板未返回窗口画面。")
                return response.read(), "image/png"
            result = json.load(response)
            if result.get("ok") is not True:
                raise ValueError(result.get("error") or "窗口未确认点击。")
            return result
    except HTTPError as exc:
        try:
            message = json.loads(exc.read()).get("error")
        except (ValueError, AttributeError):
            message = None
        raise ValueError(message or f"账号面板返回 HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("账号面板连接中断，请刷新窗口。") from None


def desktop_handle(platform, source):
    for window in desktop_windows(platform):
        if window["id"] == source:
            return int(source.rsplit("-", 1)[1]), window["minimized"]
    raise ValueError("这个客户端窗口已经关闭，请重新选择。")


def desktop_frame(platform, source):
    hwnd, minimized = desktop_handle(platform, source)
    if minimized:
        raise ValueError("窗口已最小化，点「在桌面打开」即可恢复画面。")
    try:
        import cv2
        from windows_capture import WindowsCapture
    except ImportError:
        raise ValueError("当前 Python 缺少窗口采集组件，请安装 requirements-window.txt。") from None
    capture = WindowsCapture(window_hwnd=hwnd, cursor_capture=False, draw_border=False)
    finished, images, errors = threading.Event(), [], []

    @capture.event
    def on_frame_arrived(frame, control):
        try:
            ok, encoded = cv2.imencode(".jpg", frame.frame_buffer[:, :, :3], [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok:
                images.append(encoded.tobytes())
        except Exception as exc:
            errors.append(str(exc))
        finally:
            control.stop()
            finished.set()

    @capture.event
    def on_closed():
        finished.set()

    control = capture.start_free_threaded()
    try:
        finished.wait(4)
    finally:
        control.stop()
    if not images:
        raise ValueError("微信或 QQ 的窗口画面暂不可用。" + (" " + errors[0] if errors else " 请恢复窗口后刷新。"))
    return images[0], "image/jpeg"


def foreground_window(platform, source):
    hwnd, minimized = desktop_handle(platform, source)
    user = ctypes.windll.user32
    target = wintypes.HWND(hwnd)
    if minimized:
        user.ShowWindowAsync(target, 9)
    if not user.SetForegroundWindow(target) and user.GetForegroundWindow() != hwnd:
        user.FlashWindow(target, True)
        return {"message": "已闪烁任务栏图标，点击即可进入客户端。"}
    return {"message": "已打开桌面客户端。"}
