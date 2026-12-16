"""Local settings; API keys are protected by the current Windows user's DPAPI."""

from __future__ import annotations

import ctypes
import json
import os
import threading
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

QQ_GLM_MODEL = "glm-5.3-flash"
QQ_GLM_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
DEEPSEEK_CHAT_EFFORTS = ("off", "low", "high", "max")

DEFAULTS = {
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-flash",
    "deepseek_chat_effort": "off",
    "persona": "你是一位自然、真诚、有分寸的聊天伙伴。",
    "reply_rules": "用自然的中文口语回应对方的重点。可以拆成几句话，也可以让对话自然结束。",
    "max_reply_chars": 300,
    "debounce_seconds": 2.0,
    "mode": "preview",
    "qq_all_friends": False,
    "qq_all_private": False,
    "include_selected_wechat": False,
    "qq_private_persona": "",
    "qq_private_provider": "default",
    "contacts": [],
}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    if os.name != "nt":
        raise ValueError("API Key 加密保存需要 Windows。")

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    name = "CryptProtectData" if encrypt else "CryptUnprotectData"
    func = getattr(crypt, name)
    func.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    func.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if not func(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ValueError("无法使用当前 Windows 用户加密或读取 API Key。")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel.LocalFree(target.pbData)


class ConfigStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "settings.json"
        self.secret_path = self.directory / "api-key.dpapi"
        self.qq_private_secret_path = self.directory / "glm-standard-test.dpapi"
        self.lock = threading.RLock()

    def get(self):
        with self.lock:
            cfg = dict(DEFAULTS, contacts=[])
            if self.path.exists():
                cfg.update(json.loads(self.path.read_text(encoding="utf-8")))
            for contact in cfg["contacts"]:
                contact.setdefault("platform", "qq")
                contact.setdefault("mode", "inherit")
                contact.setdefault("persona", "")
                contact.setdefault("relationship", "")
            return cfg

    def public(self):
        return dict(self.get(), api_key_set=self.secret_path.exists(),
                    qq_private_api_key_set=self.qq_private_secret_path.is_file())

    def qq_private_key(self):
        with self.lock:
            try:
                encrypted = self.qq_private_secret_path.read_bytes()
            except FileNotFoundError:
                raise ValueError("缺少 QQ 私聊专用的智谱 API Key（glm-standard-test.dpapi）。") from None
            try:
                key = _dpapi(encrypted, False).decode("utf-8").strip()
            except ValueError:
                raise ValueError("无法读取 QQ 私聊专用的智谱 API Key，请检查本机密钥。") from None
            if not key or any(ord(c) < 32 or ord(c) == 127 for c in key):
                raise ValueError("QQ 私聊专用的智谱 API Key 格式无效。")
            return key

    def key(self):
        with self.lock:
            if not self.secret_path.exists():
                if urlsplit(self.get()["base_url"]).hostname in ("127.0.0.1", "localhost", "::1"):
                    return ""
                raise ValueError("请先输入并保存 API Key。")
            return _dpapi(self.secret_path.read_bytes(), False).decode("utf-8")

    def save(self, values):
        with self.lock:
            cfg = self.get()
            for name in ("base_url", "model", "persona", "reply_rules"):
                if name in values:
                    value = values[name]
                    if not isinstance(value, str) or len(value) > 16000:
                        raise ValueError("配置内容无效或过长。")
                    cfg[name] = value.strip()
            parsed = urlsplit(cfg["base_url"])
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("API 地址需为不含凭据、查询参数的 HTTP(S) 地址。")
            if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                raise ValueError("远程 API 请使用 HTTPS；HTTP 仅用于本机模型服务。")
            if not cfg["model"] or not cfg["persona"]:
                raise ValueError("请填写模型名称和人设。")
            effort = values.get("deepseek_chat_effort", cfg["deepseek_chat_effort"])
            if effort not in DEEPSEEK_CHAT_EFFORTS:
                raise ValueError("DeepSeek 思考强度应为关闭、低、高或最高。")
            cfg["deepseek_chat_effort"] = effort
            cfg["mode"] = values.get("mode", cfg["mode"])
            if cfg["mode"] not in ("preview", "auto"):
                raise ValueError("回复模式无效。")
            for option in ("qq_all_friends", "qq_all_private", "include_selected_wechat"):
                if option in values:
                    if type(values[option]) is not bool:
                        raise ValueError("QQ 私聊监听开关无效。")
                    cfg[option] = values[option]
            if "qq_private_persona" in values:
                if values["qq_private_persona"] not in ("", "linmian"):
                    raise ValueError("QQ 私聊角色无效。")
                cfg["qq_private_persona"] = values["qq_private_persona"]
            if "qq_private_provider" in values:
                route = values["qq_private_provider"]
                if route not in ("default", QQ_GLM_MODEL):
                    raise ValueError("QQ 私聊模型选择无效。")
                if route == QQ_GLM_MODEL and not self.qq_private_secret_path.is_file():
                    raise ValueError("缺少 QQ 私聊专用的智谱 API Key（glm-standard-test.dpapi）。")
                cfg["qq_private_provider"] = route
            for name, lo, hi, cast in (
                ("max_reply_chars", 10, 2000, int),
                ("debounce_seconds", 0.5, 15, float),
            ):
                try:
                    value = cast(values.get(name, cfg[name]))
                except (ValueError, TypeError, OverflowError):
                    raise ValueError("回复长度或合并等待时间无效。") from None
                if not lo <= value <= hi:
                    raise ValueError("回复长度需为 10–2000 字，合并等待需为 0.5–15 秒。")
                cfg[name] = value
            key = values.get("api_key", "")
            if not isinstance(key, str) or len(key) > 8000 or any(c in key for c in "\r\n"):
                raise ValueError("API Key 格式无效。")
            if key.strip():
                encrypted = _dpapi(key.strip().encode("utf-8"), True)
                tmp = self.secret_path.with_suffix(".tmp")
                tmp.write_bytes(encrypted)
                os.replace(tmp, self.secret_path)
            atomic_json(self.path, cfg)
            return self.public()

    def add_contact(self, contact):
        with self.lock:
            cfg = self.get()
            if any(c["contact_id"] == contact["contact_id"] for c in cfg["contacts"]):
                raise ValueError("此会话已加入工作台。")
            contacts = list(cfg["contacts"])
            contacts.append(contact)
            cfg["contacts"] = contacts
            atomic_json(self.path, cfg)

    def update_contact(self, contact_id, values):
        with self.lock:
            cfg = self.get()
            contact = next((c for c in cfg["contacts"] if c["contact_id"] == contact_id), None)
            if contact is None:
                raise ValueError("会话不存在。")
            contact.update(contact_policy(values))
            atomic_json(self.path, cfg)
            return dict(contact)

    def remove_contact(self, contact_id):
        with self.lock:
            cfg = self.get()
            cfg["contacts"] = [c for c in cfg["contacts"] if c["contact_id"] != contact_id]
            atomic_json(self.path, cfg)


def contact_policy(values):
    result = {}
    if "mode" in values:
        if values["mode"] not in ("inherit", "review", "auto", "paused"):
            raise ValueError("会话模式无效。")
        result["mode"] = values["mode"]
    for field in ("persona", "relationship"):
        if field in values:
            value = values[field]
            if not isinstance(value, str) or len(value) > 16000:
                raise ValueError("人设或关系备注无效。")
            result[field] = value.strip()
    return result
