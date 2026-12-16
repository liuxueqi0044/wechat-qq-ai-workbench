"""Run the installed WeChat MCP server with a row-aligned history projection.

The upstream history output maps native row IDs to opaque OneBot numbers and
omits the direction flag. The upstream wait and send-result tools both use
native row IDs. Use the same verified contact and read-only cache in history
so manual messages and our own sends can be distinguished by exact identity.
All other tools, including send, are the installed implementation.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
from pathlib import Path
import sqlite3
import sys


def recent_rows(path: Path, account: str, target: str, count: int, decode):
    table = "Msg_" + hashlib.md5(target.encode("utf-8")).hexdigest()
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if not exists:
            return []
        rows = db.execute(
            f'SELECT m.local_id, m.server_id, m.local_type, m.create_time, m.message_content, n.user_name '
            f'FROM "{table}" AS m LEFT JOIN Name2Id AS n ON n.rowid=m.real_sender_id '
            'ORDER BY m.local_id DESC LIMIT ?', (count,),
        ).fetchall()
    messages = []
    for lid, sid, kind, timestamp, content, sender in reversed(rows):
        is_text = kind & 0xFFFFFFFF == 1
        if is_text and not sender:
            raise ValueError("微信历史记录缺少可识别的发送者")
        messages.append({"local_id": lid, "server_id": str(sid or ""), "local_type": kind,
                         "time": timestamp, "sender_id": sender or "", "is_self": account == sender,
                         "text": (decode(content) or "") if is_text else ""})
    return messages


def main():
    server = Path.home() / ".dsh/automation/weixin/server/main.py"
    sys.path.insert(0, str(server.parent))
    spec = importlib.util.spec_from_file_location("installed_wechat_plugin", server)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    class WorkbenchBridge(plugin.Bridge):
        def history(self, contact_id, kind="private", count=20):
            count = plugin._integer(count, 1, 100, "count")
            self._require_owned()
            self._resolve(contact_id, kind)
            path, account = self._cache()
            try:
                rows = recent_rows(path, account, contact_id, count, self._decode)
            except ValueError as exc:
                raise plugin.OperationError(str(exc)) from None
            return {"messages": rows, "contact_id": contact_id, "kind": kind}

    plugin.serve(WorkbenchBridge())


if __name__ == "__main__":
    main()
