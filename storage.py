"""SQLite inbox, conversation versions and a durable per-bubble outbox."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from functools import cmp_to_key
from pathlib import Path

MANUAL_REPLY_SECONDS = 120
QQ_SUPERSEDED = "qq_private_reply_superseded"
QQ_SEND_BUSY = "another_qq_send_is_in_progress"
QQ_BUSY_RETRY_DELAYS = (2, 6)
QQ_RETRYABLE_WINDOW_ERRORS = (
    "target_not_verified_unique_independent_chat_required:matches=0",
    "target_not_verified_independent_chat_not_activated_by_navigation",
)
SUPERSEDED_LABEL = "发送前会话已有新消息，本轮未发的回复已取消"
QQ_EDITOR_BLOCKS = {
    "existing_user_draft_preserved": ("draft_wait", "QQ 输入框已有内容，已保留原文，本条未发送"),
    "empty_editor_not_proven_existing_draft_preserved": (
        "editor_unverified", "暂时无法确认 QQ 输入框为空，本条未发送"
    ),
}


def native_order(message):
    order = message.get("source_order")
    table = message.get("source_table") or "c2c_msg_table"
    return (order, table) if type(order) is int and table in ("c2c_msg_table", "c2c_temp_msg_table") else (None, None)


def follows(row, other):
    """Compare QQ chronology; receipt order only breaks a tie with no native evidence."""
    if row["timestamp"] != other["timestamp"]:
        return row["timestamp"] > other["timestamp"]
    if (row["source_table"] and row["source_table"] == other["source_table"]
            and row["source_order"] is not None and other["source_order"] is not None
            and row["source_order"] != other["source_order"]):
        return row["source_order"] > other["source_order"]
    return row["rowid"] > other["rowid"]


def message_content(cid, msg):
    """Project adapter rows to text and an image count. Never store attachment payloads."""
    text = str(msg.get("text") or "") if msg.get("text_parsed") else ""
    attachments = msg.get("attachments") if cid.startswith("qq:private:") else None
    if attachments:
        if not isinstance(attachments, list):
            return (text + "\n" if text.strip() else "") + "［图片信息无效］", -1
        images = [a for a in attachments if isinstance(a, dict) and a.get("type") == "image"]
        if images:
            if any(type(a.get("index")) is not int or a["index"] != i for i, a in enumerate(images)):
                return (text + "\n" if text.strip() else "") + "［图片信息无效］", -1
            label = f"［图片 {len(images)} 张］"
            return (text + "\n" if text.strip() else "") + label, len(images)
    return (text if text.strip() else ""), 0


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.memory_account = None
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inbox (
                    contact_id TEXT, message_id TEXT, text TEXT, sender TEXT, timestamp REAL,
                    received REAL, state TEXT DEFAULT 'pending', PRIMARY KEY(contact_id,message_id));
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,contact_id TEXT,display_name TEXT,incoming TEXT,
                    reply TEXT DEFAULT '',status TEXT,error TEXT DEFAULT '',created REAL,
                    message_ids TEXT,request_id TEXT);
                CREATE INDEX IF NOT EXISTS jobs_contact_time ON jobs(contact_id,created);
                CREATE TABLE IF NOT EXISTS memory (
                    id INTEGER PRIMARY KEY, contact_id TEXT,role TEXT,content TEXT);
                CREATE TABLE IF NOT EXISTS contact_memory (
                    account TEXT NOT NULL, contact_id TEXT NOT NULL, summary TEXT NOT NULL,
                    revision INTEGER NOT NULL, first_id INTEGER NOT NULL, last_id INTEGER NOT NULL,
                    updated_at REAL NOT NULL, PRIMARY KEY(account,contact_id));
                CREATE TABLE IF NOT EXISTS cursors (contact_id TEXT PRIMARY KEY,token TEXT);
                CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY,time REAL,level TEXT,message TEXT);
                CREATE TABLE IF NOT EXISTS sessions (
                    contact_id TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
                    phase TEXT DEFAULT 'idle',next_state TEXT DEFAULT 'active',due_at REAL);
                CREATE TABLE IF NOT EXISTS qq_friend_sessions (
                    contact_id TEXT PRIMARY KEY,display_name TEXT NOT NULL,mode TEXT DEFAULT 'inherit',
                    persona TEXT DEFAULT '',relationship TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS bubbles (
                    job_id TEXT, seq INTEGER, text TEXT NOT NULL,gap_sec REAL NOT NULL,
                    request_id TEXT NOT NULL UNIQUE,status TEXT NOT NULL DEFAULT 'pending',
                    sent_at REAL, PRIMARY KEY(job_id,seq));
            """)
            for table, columns in {
                "jobs": {
                    "revision": "INTEGER DEFAULT 0",
                    "action": "TEXT",
                    "reason": "TEXT",
                    "next_state": "TEXT",
                    "initial_delay_sec": "REAL",
                    "due_at": "REAL",
                    "inbox_watermark": "INTEGER",
                    "qq_friends_scope": "INTEGER DEFAULT 0",
                    "qq_private_scope": "INTEGER DEFAULT 0",
                    "memory_account": "TEXT",
                    "manual_handoff_due": "INTEGER NOT NULL DEFAULT 0",
                    "image_waited": "INTEGER NOT NULL DEFAULT 0",
                    "handoff_manual_id": "TEXT",
                    "qq_lock_recovery": "INTEGER NOT NULL DEFAULT 0",
                },
                # Entries written before the private feed were verified friends.
                "qq_friend_sessions": {"is_friend": "INTEGER DEFAULT 1"},
                "inbox": {"image_count": "INTEGER NOT NULL DEFAULT 0", "source_account": "TEXT",
                          "source_order": "INTEGER", "source_table": "TEXT"},
                "memory": {"timestamp": "REAL", "message_id": "TEXT", "account": "TEXT", "source_sender": "TEXT"},
                "bubbles": {"settled_at": "REAL", "qq_busy_retries": "INTEGER NOT NULL DEFAULT 0"},
            }.items():
                existing = {
                    r["name"] for r in db.execute(f"PRAGMA table_info({table})")
                }
                if table == "inbox":
                    migrate_owner_accounts = "source_account" not in existing
                for name, definition in columns.items():
                    if name not in existing:
                        db.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                        )
            db.execute("UPDATE bubbles SET status='unknown' WHERE status='sending'")
            db.execute(
                "UPDATE jobs SET status='unknown',error='程序在发送确认前退出，请核对回执' WHERE status='sending'"
            )
            db.execute(
                "UPDATE jobs SET status='interrupted',due_at=NULL WHERE status IN ('generating','ready','preview','scheduled','deferred','waiting_image')"
            )
            db.execute("UPDATE bubbles SET status='cancelled' WHERE status='pending'")
            # Before this interruption was recognised, old plans were offered for retry.
            db.execute("""UPDATE jobs SET status='cancelled',due_at=NULL WHERE contact_id LIKE 'qq:private:%'
                          AND status='blocked_before_send' AND error=?""", (QQ_SUPERSEDED,))
            db.execute("""UPDATE bubbles SET status='cancelled' WHERE status='blocked_before_send'
                          AND job_id IN (SELECT id FROM jobs WHERE status='cancelled')""")
            # A lock refusal happens before the adapter opens the send ledger. Restore
            # only this exact legacy case with a unique original request for replay.
            for refused in db.execute(
                """SELECT j.id,b.request_id FROM jobs j JOIN bubbles b ON b.job_id=j.id
                   WHERE j.contact_id LIKE 'qq:%' AND j.status='unknown' AND j.error=? AND b.status='unknown'
                   GROUP BY j.id HAVING COUNT(*)=1""", ("传输中断，等待核对：" + QQ_SEND_BUSY,)
            ).fetchall():
                db.execute("UPDATE bubbles SET status='blocked_before_send' WHERE request_id=?", (refused["request_id"],))
                db.execute("""UPDATE jobs SET status='blocked_before_send',error=?,qq_lock_recovery=1
                              WHERE id=?""", (QQ_SEND_BUSY, refused["id"]))
            db.execute("UPDATE inbox SET state='interrupted' WHERE state='pending'")
            db.execute(
                "UPDATE sessions SET phase='idle',due_at=NULL,revision=revision+1"
            )
            db.execute("CREATE INDEX IF NOT EXISTS memory_contact_time ON memory(contact_id,COALESCE(timestamp,0) DESC,id DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS memory_account_seq ON memory(account,contact_id,id)")
            db.execute("CREATE INDEX IF NOT EXISTS inbox_manual_clock ON inbox(contact_id,source_account,state,timestamp)")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS memory_account_message ON memory(account,contact_id,message_id)
                          WHERE account IS NOT NULL AND message_id IS NOT NULL""")
            if migrate_owner_accounts:
                # Only assign old ownership records when one verified account has this native ID.
                db.execute("""UPDATE inbox AS i SET source_account=(SELECT MIN(m.account) FROM memory m
                    WHERE m.contact_id=i.contact_id AND m.message_id=i.message_id AND m.account IS NOT NULL
                    HAVING COUNT(DISTINCT m.account)=1) WHERE i.state IN ('manual','bot')
                    AND i.contact_id LIKE 'qq:private:%'""")

    @contextmanager
    def db(self):
        with self.lock:
            connection = sqlite3.connect(self.path, timeout=10)
            connection.row_factory = sqlite3.Row
            try:
                with connection:
                    yield connection
            finally:
                connection.close()

    def event(self, level, message):
        with self.db() as db:
            db.execute(
                "INSERT INTO events(time,level,message) VALUES (?,?,?)",
                (time.time(), level, str(message)[:1000]),
            )
            db.execute("DELETE FROM events WHERE id < (SELECT MAX(id)-500 FROM events)")

    def events(self):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT time,level,message FROM events ORDER BY id DESC LIMIT 60"
                )
            ]

    @staticmethod
    def _job(db, row):
        result = dict(row)
        if row["status"] == "blocked_before_send" and row["error"] == QQ_SEND_BUSY:
            result["error"] = "QQ 操作锁被占用，本次未提交。可按原编号重试"
        if row["contact_id"].startswith("qq:private:"):
            issue = (row["error"] or "").partition(":")[0]
            if row["status"] == "blocked_before_send" and issue in QQ_EDITOR_BLOCKS:
                result["blocked_phase"], label = QQ_EDITOR_BLOCKS[issue]
                if row["error"] == "existing_user_draft_preserved:matching_blocked_private_intent":
                    label += "。框内文字与工作台之前未发送的回复相同"
                result["error"] = f"{label}（{row['error']}）"
            elif row["status"] == "cancelled" and issue == QQ_SUPERSEDED:
                result["error"] = SUPERSEDED_LABEL
        result["bubbles"] = [
            dict(b)
            for b in db.execute(
                "SELECT seq,text,gap_sec,request_id,status,sent_at,settled_at FROM bubbles WHERE job_id=? ORDER BY seq",
                (row["id"],),
            )
        ]
        return result

    def jobs(self, contact_id=None):
        with self.db() as db:
            where = " WHERE contact_id=?" if contact_id else ""
            rows = db.execute(
                "SELECT * FROM jobs" + where + " ORDER BY created DESC LIMIT 60",
                (contact_id,) if contact_id else (),
            )
            return [self._job(db, r) for r in rows]

    def job(self, identifier):
        with self.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise ValueError("未找到这条回复")
            return self._job(db, row)

    def cursor(self, contact_id):
        with self.db() as db:
            row = db.execute(
                "SELECT token FROM cursors WHERE contact_id=?", (contact_id,)
            ).fetchone()
            return row[0] if row else None

    def seen(self, cid, mid):
        with self.db() as db:
            return (
                db.execute(
                    "SELECT 1 FROM inbox WHERE contact_id=? AND message_id=?",
                    (cid, str(mid)),
                ).fetchone()
                is not None
            )

    @staticmethod
    def _ensure(db, cid):
        db.execute("INSERT OR IGNORE INTO sessions(contact_id) VALUES (?)", (cid,))

    def bot_receipt(self, cid, mid):
        with self.db() as db:
            return db.execute(
                "SELECT 1 FROM inbox WHERE contact_id=? AND message_id=? AND state='bot'",
                (cid, str(mid)),
            ).fetchone() is not None

    def session(self, cid):
        with self.db() as db:
            self._ensure(db, cid)
            return dict(
                db.execute(
                    "SELECT * FROM sessions WHERE contact_id=?", (cid,)
                ).fetchone()
            )

    def remember_qq_peer(self, cid, name, is_friend):
        with self.db() as db:
            self._ensure(db, cid)
            db.execute(
                """INSERT INTO qq_friend_sessions(contact_id,display_name,is_friend) VALUES(?,?,?)
                   ON CONFLICT(contact_id) DO UPDATE SET display_name=excluded.display_name,
                   is_friend=excluded.is_friend""",
                (cid, name, is_friend),
            )

    def qq_sessions(self, scope):
        with self.db() as db:
            return [dict(r, platform="qq", kind="private", scope_source="qq_" + scope)
                    for r in db.execute("""SELECT f.*,s.phase,s.revision,s.next_state,s.due_at
                    FROM qq_friend_sessions f JOIN sessions s USING(contact_id)
                    WHERE ?='private' OR f.is_friend=1
                    ORDER BY s.rowid DESC""", (scope,))]

    def set_qq_peer_policy(self, cid, policy):
        with self.db() as db:
            db.execute(
                """UPDATE qq_friend_sessions SET mode=?,persona=?,relationship=?
                   WHERE contact_id=?""",
                (policy["mode"], policy["persona"], policy["relationship"], cid),
            )

    @staticmethod
    def _invalidate(db, cid, reason, phase):
        Store._ensure(db, cid)
        db.execute(
            "UPDATE sessions SET revision=revision+1,phase=?,due_at=NULL WHERE contact_id=?",
            (phase, cid),
        )
        # An already-submitted bubble keeps its receipt even if its parent is interrupted.
        db.execute(
            """UPDATE bubbles SET status='cancelled' WHERE status='pending'
                      AND job_id IN (SELECT id FROM jobs WHERE contact_id=?)""",
            (cid,),
        )
        db.execute(
            """UPDATE jobs SET status='cancelled',error=?,due_at=NULL WHERE contact_id=?
                      AND status IN ('generating','ready','preview','scheduled','deferred','waiting_image')""",
            (reason, cid),
        )

    @staticmethod
    def _expire_blocked(db, cid, reason):
        db.execute("""UPDATE bubbles SET status='cancelled' WHERE status='blocked_before_send'
                      AND job_id IN (SELECT id FROM jobs WHERE contact_id=? AND status='blocked_before_send')""", (cid,))
        db.execute(
            "UPDATE jobs SET status='cancelled',error=? WHERE contact_id=? AND status='blocked_before_send'",
            (reason, cid),
        )

    def invalidate(self, cid, reason, phase="idle", expire_blocked=True, discard_held=False):
        with self.db() as db:
            self._invalidate(db, cid, reason, phase)
            if expire_blocked:
                self._expire_blocked(db, cid, reason)
            db.execute(
                "UPDATE inbox SET state='cancelled' WHERE contact_id=? AND state='pending'",
                (cid,),
            )
            if discard_held:
                self._pause_held(db, cid)

    def receive(self, contact_id, messages, cursor, since):
        return self.observe(
            contact_id,
            [
                m
                for m in messages
                if not m.get("is_self")
                and message_content(contact_id, m)[0]
            ],
            cursor,
            since,
        )

    @staticmethod
    def _last_owner(db, cid, account):
        rows = db.execute(
            """SELECT rowid,* FROM inbox WHERE contact_id=? AND source_account IS ?
               AND state IN ('manual','bot','manual_done') ORDER BY timestamp DESC,rowid DESC""", (cid, account))
        latest = rows.fetchone()
        for row in rows:
            if row["timestamp"] != latest["timestamp"]:
                break
            if follows(row, latest):
                latest = row
        return latest

    @staticmethod
    def _set_wait(db, cid, account):
        owner = Store._last_owner(db, cid, account)
        if owner is None or owner["state"] != "manual":
            db.execute("UPDATE sessions SET phase='buffering',due_at=NULL WHERE contact_id=? AND phase='manual_wait'", (cid,))
            return
        first = db.execute("SELECT MIN(timestamp) FROM inbox WHERE contact_id=? AND source_account IS ? AND state='pending'",
                           (cid, account)).fetchone()[0]
        if first is not None:
            db.execute("UPDATE sessions SET phase='manual_wait',due_at=? WHERE contact_id=?",
                       (first + MANUAL_REPLY_SECONDS, cid))

    @staticmethod
    def _apply_manual(db, cid, row, account):
        """Mark earlier inputs answered without cancelling a later turn on a history backfill."""
        active = db.execute("""SELECT i.rowid,i.* FROM inbox i WHERE i.contact_id=? AND i.source_account IS ?
            AND (i.state='pending' OR i.state IN (SELECT id FROM jobs WHERE contact_id=?
                AND status IN ('generating','preview','deferred','scheduled','waiting_image','sending','blocked_before_send')))""",
                            (cid, account, cid)).fetchall()
        newer = False
        for item in active:
            if follows(item, row):
                newer = True
            elif item["state"] == "pending":
                db.execute("UPDATE inbox SET state='answered' WHERE rowid=?", (item["rowid"],))
        return newer

    def held_wechat_since(self, cid):
        with self.db() as db:
            return db.execute("""SELECT MIN(timestamp) FROM inbox WHERE contact_id=?
                AND state IN ('receipt_peer','receipt_self')""", (cid,)).fetchone()[0]

    def unknown_jobs(self, cid):
        with self.db() as db:
            return [self._job(db, r) for r in db.execute(
                "SELECT * FROM jobs WHERE contact_id=? AND status='unknown' ORDER BY created", (cid,))]

    def retire_qq_plan(self, job, bubble):
        """Retire only this obsolete plan; keep the original bubble and its unknown result."""
        with self.db() as db:
            changed = db.execute(
                """UPDATE jobs SET status='cancelled',due_at=NULL,
                       error='该私聊已有后续消息，旧计划已结束。原气泡仍未确认。' || COALESCE(error,'')
                   WHERE id=? AND contact_id=? AND contact_id LIKE 'qq:private:%' AND memory_account=?
                   AND status='unknown' AND EXISTS (
                       SELECT 1 FROM bubbles WHERE job_id=jobs.id AND request_id=? AND status='unknown')""",
                (job["id"], job["contact_id"], self.memory_account, bubble["request_id"]),
            ).rowcount
            if changed:
                db.execute("UPDATE bubbles SET status='cancelled' WHERE job_id=? AND status='pending'", (job["id"],))
                db.execute("""UPDATE sessions SET phase='idle',due_at=NULL
                              WHERE contact_id=? AND phase='error' AND revision=?""",
                           (job["contact_id"], job["revision"]))

    def observe(self, cid, messages, cursor, since, paused=False, hold_wechat=False):
        """One transaction admits real observations and invalidates superseded plans."""
        accepted = 0
        private = cid.startswith("qq:private:")
        account = self.memory_account if private else None
        with self.db() as db:
            if cid.startswith("wechat:") and not hold_wechat:
                # settle() has already relabelled the exact sent row as 'bot'. Replay the rest
                # in native order with new observations in the same transaction as cursor advance.
                held = db.execute("""SELECT message_id,text,sender,timestamp,state,source_order FROM inbox
                    WHERE contact_id=? AND state IN ('receipt_peer','receipt_self')""", (cid,)).fetchall()
                if held:
                    messages = [r for r in messages if isinstance(r.get("timestamp"), (int, float))
                                and r["timestamp"] >= since]
                    messages.extend(dict(message_id=r["message_id"], text=r["text"], text_parsed=True,
                                         sender_id=r["sender"], timestamp=r["timestamp"], local_id=r["source_order"],
                                         is_self=r["state"] == "receipt_self") for r in held)
                    messages.sort(key=lambda r: (r["timestamp"], r.get("local_id") or 0))
                    db.execute("DELETE FROM inbox WHERE contact_id=? AND state IN ('receipt_peer','receipt_self')", (cid,))
                    since = 0
            for msg in messages:
                if private and msg.get("qq_event_kind"):
                    continue
                stamp = msg.get("timestamp")
                if (
                    not msg.get("message_id")
                    or not isinstance(stamp, (float, int))
                    or stamp < since
                ):
                    continue
                own = bool(msg.get("is_self"))
                text, image_count = message_content(cid, msg)
                text = text or "［非文字消息，内容无法读取］"
                mid = str(msg["message_id"])
                state = "manual" if own else ("observed" if paused else "pending")
                order, table = native_order(msg)
                if hold_wechat:
                    state = "receipt_self" if own else "receipt_peer"
                    if paused:
                        state = "observed"
                    order, table = msg.get("local_id"), "wechat"
                inserted = db.execute(
                    """INSERT OR IGNORE INTO inbox
                       (contact_id,message_id,text,sender,timestamp,received,state,image_count,source_account,source_order,source_table)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cid,
                        mid,
                        text,
                        str(msg.get("sender_id") or ""),
                        stamp,
                        time.time(),
                        state,
                        image_count, account, order, table,
                    ),
                ).rowcount
                if not inserted:
                    if private and own and order is not None:
                        db.execute("""UPDATE inbox SET source_order=?,source_table=? WHERE contact_id=? AND
                                   message_id=? AND source_account IS ? AND source_order IS NULL""",
                                   (order, table, cid, mid, account))
                    if self.memory_account and cid.startswith("qq:private:"):
                        self._record(db, cid, "assistant" if own else "user", text, stamp, mid,
                                     msg.get("sender_id"), account=self.memory_account)
                    continue
                accepted += 1
                if hold_wechat and not paused:
                    continue
                self._record(db, cid, "assistant" if own else "user", text, stamp, mid,
                             msg.get("sender_id"), account=account)
                if hold_wechat:
                    continue
                if private:
                    row = db.execute("SELECT rowid,* FROM inbox WHERE contact_id=? AND message_id=?", (cid, mid)).fetchone()
                    latest = self._last_owner(db, cid, account)
                    if latest is not None and follows(latest, row):
                        if not own and not paused:
                            db.execute("UPDATE inbox SET state='answered' WHERE rowid=?", (row["rowid"],))
                        continue
                    if own and self._apply_manual(db, cid, row, account):
                        session = db.execute("SELECT phase FROM sessions WHERE contact_id=?", (cid,)).fetchone()
                        if not paused and session and session[0] in ("buffering", "manual_wait"):
                            self._set_wait(db, cid, account)
                        continue
                if own and not private:
                    db.execute(
                        "UPDATE inbox SET state='answered' WHERE contact_id=? AND state='pending'",
                        (cid,),
                    )
                elif not own and not paused and private:
                    # A correction during planning retains unanswered images and the first
                    # waiting input, so a replacement handoff keeps its original deadline.
                    db.execute(
                        """UPDATE inbox SET state='pending' WHERE contact_id=?
                           AND state IN (SELECT j.id FROM jobs j WHERE j.contact_id=?
                               AND (inbox.image_count>0 OR j.manual_handoff_due=1)
                               AND (j.status IN ('generating','preview','scheduled','deferred')
                                    OR (j.status='cancelled' AND j.error=?
                                        AND j.revision=(SELECT revision FROM sessions WHERE contact_id=j.contact_id)))
                               AND NOT (inbox.image_count>0 AND j.image_waited=1)
                               AND NOT EXISTS (SELECT 1 FROM bubbles b WHERE b.job_id=j.id
                                               AND b.status NOT IN ('pending','cancelled')))""",
                        (cid, cid, QQ_SUPERSEDED),
                    )
                phase = "paused" if paused else ("idle" if own else "buffering")
                reason = "本人已在客户端回复" if own else "对方发来了新消息"
                self._invalidate(db, cid, reason, phase)
                self._expire_blocked(db, cid, reason)
                if private and not own and not paused:
                    self._set_wait(db, cid, account)
            if cursor is not None:
                db.execute(
                    "INSERT INTO cursors VALUES(?,?) ON CONFLICT(contact_id) DO UPDATE SET token=excluded.token",
                    (cid, cursor),
                )
        return accepted

    def set_memory_account(self, account):
        if account is not None and (not isinstance(account, str) or not account.strip()):
            raise ValueError("QQ 记忆账号无效。")
        with self.lock:
            self.memory_account = account

    def _record(self, db, cid, role, text, stamp, mid, sender=None, *, account):
        account = account if cid.startswith("qq:private:") else None
        if cid.startswith("wechat:") and mid and db.execute(
                "SELECT 1 FROM memory WHERE contact_id=? AND message_id=? LIMIT 1", (cid, mid)).fetchone():
            return
        if account and mid:
            if db.execute("SELECT 1 FROM memory WHERE account=? AND contact_id=? AND message_id=?",
                          (account, cid, mid)).fetchone():
                return
            # Older versions did not store the local account. A verified native
            # row may adopt a matching old record; other contacts/rows stay unassigned.
            legacy = db.execute(
                """SELECT id FROM memory WHERE account IS NULL AND contact_id=? AND message_id=?
                   AND role=? AND content IN (?,?) ORDER BY id LIMIT 1""",
                (cid, mid, role, text, f"{sender}: {text}" if sender else text)).fetchone()
            if legacy:
                # A newly verified historical row needs a fresh sequence number even
                # when its native timestamp is older than a committed summary.
                db.execute("""UPDATE memory SET account=?,source_sender=?,content=?,
                           id=(SELECT COALESCE(MAX(id),0)+1 FROM memory) WHERE id=?""",
                           (account, sender, text, legacy[0]))
                return
        db.execute(
            "INSERT INTO memory(contact_id,role,content,timestamp,message_id,account,source_sender) VALUES (?,?,?,?,?,?,?)",
            (cid, role, text, stamp, mid, account, sender),
        )

    def import_contact_history(self, account, cid, messages):
        """Restore verified native history without enqueuing old messages or modifying the outbox."""
        with self.db() as db:
            if not account or account != self.memory_account or not cid.startswith("qq:private:"):
                return False
            for msg in messages:
                mid = str(msg.get("message_id") or "")
                text, _ = message_content(cid, msg)
                if mid and text and isinstance(msg.get("is_self"), bool):
                    self._record(db, cid, "assistant" if msg["is_self"] else "user", text,
                                 msg.get("timestamp"), mid, msg.get("sender_id"), account=account)
            return True

    def reset_memory(self, cid, messages):
        with self.db() as db:
            self._ensure(db, cid)
            for msg in messages:
                mid = str(msg.get("message_id") or "")
                if not mid:
                    continue
                stamp = msg.get("timestamp")
                text, image_count = message_content(cid, msg)
                account = self.memory_account if cid.startswith("qq:private:") else None
                order, table = native_order(msg)
                added = db.execute(
                    """INSERT OR IGNORE INTO inbox
                       (contact_id,message_id,text,sender,timestamp,received,state,image_count,source_account,source_order,source_table)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cid,
                        mid,
                        text,
                        str(msg.get("sender_id") or ""),
                        stamp,
                        time.time(),
                        "baseline",
                        image_count, account, order, table,
                    ),
                ).rowcount
                if account and not added:
                    # A verified native snapshot can identify the account of pre-migration ledger rows.
                    db.execute("""UPDATE inbox SET source_account=?,source_order=?,source_table=?
                        WHERE contact_id=? AND message_id=? AND source_account IS NULL
                        AND state IN ('manual','bot','manual_done')""", (account, order, table, cid, mid))
                scoped = self.memory_account and cid.startswith("qq:private:")
                if (added or scoped) and text:
                    if not scoped and not msg.get("is_self") and msg.get("sender_id"):
                        text = f"{msg['sender_id']}: {text}"
                    self._record(
                        db,
                        cid,
                        "assistant" if msg.get("is_self") else "user",
                        text,
                        stamp,
                        mid,
                        msg.get("sender_id"),
                        account=self.memory_account,
                    )

    def timeline(self, cid, limit=100, *, account=None):
        with self.db() as db:
            scoped = account or (self.memory_account if cid.startswith("qq:private:") else None)
            if scoped:
                if self.memory_account != scoped:
                    return []
                rows = db.execute("""SELECT role,content,timestamp,message_id,source_sender AS sender
                     FROM memory WHERE account=? AND contact_id=?
                     ORDER BY COALESCE(timestamp,0) DESC,id DESC LIMIT ?""", (scoped,cid,limit)).fetchall()
                return [dict(r) for r in reversed(rows)]
            rows = db.execute(
                """SELECT m.role,m.content,m.timestamp,m.message_id,i.sender
                                FROM memory m LEFT JOIN inbox i ON i.contact_id=m.contact_id AND i.message_id=m.message_id
                                WHERE m.contact_id=? AND m.account IS NULL
                                ORDER BY COALESCE(m.timestamp,0) DESC,m.id DESC LIMIT ?""",
                (cid, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def contact_memory(self, account, cid):
        with self.db() as db:
            if account and account == self.memory_account and cid.startswith("qq:private:"):
                row = db.execute("SELECT summary,updated_at FROM contact_memory WHERE account=? AND contact_id=?",
                                 (account, cid)).fetchone()
                if row:
                    return dict(row)
            return {"summary": "", "updated_at": None}

    def memory_slice(self, account, cid, exclude_ids=()):
        result = {"summary": "", "watermark": 0, "rows": [], "through": None, "mode": "initial"}
        with self.db() as db:
            if not account or account != self.memory_account or not cid.startswith("qq:private:"):
                return result
            db.execute("BEGIN")
            checkpoint = db.execute("SELECT * FROM contact_memory WHERE account=? AND contact_id=?",
                                    (account, cid)).fetchone()
            key = (account, cid)
            # Exclude everything from the first message in the live job onward.
            # A later job can still summarize these rows with the confirmed reply.
            boundary = db.execute("""SELECT MIN(id) FROM memory WHERE account=? AND contact_id=?
                                     AND message_id IN (SELECT value FROM json_each(?))""",
                                  (*key, json.dumps(list(exclude_ids)))).fetchone()[0]
            query = """SELECT id,role,content,timestamp,message_id,source_sender AS sender
                       FROM memory WHERE account=? AND contact_id=? AND id < ?"""
            page = (*key, boundary if boundary is not None else 2**63 - 1)
            if checkpoint:
                result.update(summary=checkpoint["summary"], watermark=checkpoint["revision"], mode="incremental")
                rows = db.execute(query + " AND id>? ORDER BY id LIMIT 20",
                                  (*page, checkpoint["last_id"])).fetchall()
                if len(rows) < 20:
                    # First use starts from recent history. Revisit the earlier
                    # part a page at a time instead of losing it behind the cursor.
                    rows = db.execute(query + " AND id<? ORDER BY id DESC LIMIT 20",
                                      (*page, checkpoint["first_id"])).fetchall()[::-1]
                    result["mode"] = "backfill"
            else:
                rows = db.execute(query + " ORDER BY id DESC LIMIT 20", page).fetchall()[::-1]
            if rows:
                result["through"] = rows[0 if result["mode"] == "backfill" else -1]["id"]
                # Preserve event time when a native backfill was verified late.
                result["rows"] = [dict(r) for r in sorted(rows, key=lambda r: (r["timestamp"] or 0, r["id"]))]
            return result

    def save_contact_memory(self, account, cid, watermark, through, summary):
        """Commit a completed slice only if it still belongs to the same active account/revision."""
        with self.db() as db:
            if (not account or account != self.memory_account or not cid.startswith("qq:private:")
                    or type(through) is not int or not isinstance(summary, str) or not summary.strip()):
                return False
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT revision,first_id,last_id FROM contact_memory WHERE account=? AND contact_id=?",
                             (account,cid)).fetchone()
            if (old["revision"] if old else 0) != watermark:
                return False
            if not db.execute("SELECT 1 FROM memory WHERE id=? AND account=? AND contact_id=?",
                              (through,account,cid)).fetchone():
                return False
            if old:
                if old["first_id"] <= through <= old["last_id"]:
                    return False
                first, last = min(old["first_id"], through), max(old["last_id"], through)
            else:
                first = db.execute("""SELECT MIN(id) FROM (SELECT id FROM memory WHERE account=? AND contact_id=?
                                       AND id<=? ORDER BY id DESC LIMIT 20)""", (account,cid,through)).fetchone()[0]
                last = through
            db.execute("""INSERT INTO contact_memory VALUES(?,?,?,?,?,?,?)
                         ON CONFLICT(account,contact_id) DO UPDATE SET summary=excluded.summary,
                         revision=excluded.revision,first_id=excluded.first_id,last_id=excluded.last_id,
                         updated_at=excluded.updated_at""",
                       (account,cid,summary.strip(),watermark+1,first,last,time.time()))
            return True

    def ready_contacts(self):
        with self.db() as db:
            return {
                r[0]
                for r in db.execute(
                    """SELECT contact_id FROM sessions WHERE phase='buffering'
                    OR (phase IN ('deferred','scheduled','manual_wait','waiting_image') AND due_at<=?)""",
                    (time.time(),),
                )
            }

    def has_inflight(self):
        with self.db() as db:
            return db.execute("""SELECT EXISTS(SELECT 1 FROM inbox WHERE state IN ('pending','receipt_peer','receipt_self'))
                OR EXISTS(SELECT 1 FROM jobs WHERE status IN
                ('generating','ready','preview','scheduled','deferred','sending','waiting_image')
                OR (status='unknown' AND contact_id LIKE 'wechat:%'))""").fetchone()[0] == 1

    def park_image(self, job, due_at, error):
        with self.db() as db:
            parked = db.execute("""UPDATE jobs SET status='waiting_image',due_at=?,error=?,image_waited=1
                WHERE id=? AND status='generating' AND revision=(
                SELECT revision FROM sessions WHERE contact_id=?)""",
                (due_at, error, job["id"], job["contact_id"])).rowcount
            if parked:
                db.execute("UPDATE sessions SET phase='waiting_image',due_at=? WHERE contact_id=?",
                           (due_at, job["contact_id"]))
            return bool(parked)

    def resume_image(self, cid):
        with self.db() as db:
            row = db.execute("""UPDATE jobs SET status='generating',due_at=NULL,error=''
                WHERE contact_id=? AND status='waiting_image' AND due_at<=?
                AND revision=(SELECT revision FROM sessions WHERE contact_id=? AND phase='waiting_image')
                RETURNING *""", (cid, time.time(), cid)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE sessions SET phase='thinking',due_at=NULL WHERE contact_id=?", (cid,))
            return dict(row, image_retry=True)

    def history(self, contact_id):
        return [
            {"role": r["role"], "content": r["content"]}
            for r in self.timeline(contact_id, 30)
        ]

    def inputs(self, job):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT message_id,text,timestamp,sender,image_count FROM inbox
                WHERE contact_id=? AND state=? ORDER BY timestamp,received,rowid""",
                    (job["contact_id"], job["id"]),
                )
            ]

    def last_decision(self, cid, *, account=None):
        with self.db() as db:
            if account is not None and self.memory_account != account:
                return None
            row = db.execute(
                """SELECT action,reason,next_state,status,created FROM jobs WHERE contact_id=?
                   AND memory_account IS ? AND action IS NOT NULL ORDER BY created DESC LIMIT 1""",
                (cid, account or (self.memory_account if cid.startswith("qq:private:") else None)),
            ).fetchone()
            return dict(row) if row else None

    def batch(self, contact, debounce):
        cid = contact["contact_id"]
        account = self.memory_account if cid.startswith("qq:private:") else None
        with self.db() as db:
            self._ensure(db, cid)
            session = db.execute(
                "SELECT * FROM sessions WHERE contact_id=?", (cid,)
            ).fetchone()
            handoff = session["phase"] == "manual_wait"
            if handoff and (session["due_at"] is None or session["due_at"] > time.time()):
                return None
            owner = self._last_owner(db, cid, account) if handoff else None
            if (
                session["phase"] == "deferred"
                and session["due_at"] is not None
                and session["due_at"] <= time.time()
            ):
                prior = db.execute(
                    "SELECT * FROM jobs WHERE contact_id=? AND status='deferred' ORDER BY created DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if not prior:
                    return None
                db.execute(
                    "UPDATE jobs SET status='rechecked',due_at=NULL WHERE id=?",
                    (prior["id"],),
                )
                incoming = "上次决定稍后复查。请结合已有对话与当前时间重新决定。"
                rows = db.execute(
                    """SELECT message_id FROM inbox WHERE contact_id=? AND state=? AND image_count>0
                       ORDER BY timestamp,received,rowid""", (cid, prior["id"]),
                ).fetchall()
                if rows:
                    db.execute("UPDATE inbox SET state='pending' WHERE contact_id=? AND state=? AND image_count>0",
                               (cid, prior["id"]))
            else:
                rows = db.execute(
                    """SELECT rowid,* FROM inbox WHERE contact_id=? AND state='pending'
                       AND source_account IS ? ORDER BY timestamp,received,rowid""", (cid, account),
                ).fetchall()
                if cid.startswith("qq:private:"):
                    rows.sort(key=cmp_to_key(lambda a, b: int(follows(a,b)) - int(follows(b,a))))
                if (
                    not rows
                    or (not handoff and time.time() - max(r["received"] for r in rows) < debounce)
                ):
                    return None
                incoming = "\n".join(
                    f"{r['sender']}: {r['text']}"
                    if contact["kind"] == "group"
                    else r["text"]
                    for r in rows
                )
            identifier = uuid.uuid4().hex
            ids = [r["message_id"] for r in rows]
            db.execute(
                "UPDATE inbox SET state=? WHERE contact_id=? AND source_account IS ? AND state='pending'",
                (identifier, cid, account),
            )
            db.execute(
                """INSERT INTO jobs(id,contact_id,display_name,incoming,status,created,message_ids,request_id,revision,inbox_watermark,qq_friends_scope,qq_private_scope,memory_account,manual_handoff_due,handoff_manual_id)
                          VALUES(?,?,?,?,'generating',?,?,?,?,?,?,?,?,?,?)""",
                (
                    identifier,
                    cid,
                    contact["display_name"],
                    incoming,
                    time.time(),
                    json.dumps(ids),
                    "qqai_" + identifier,
                    session["revision"],
                    (prior["inbox_watermark"] if session["phase"] == "deferred" else rows[-1]["rowid"]),
                    int(contact.get("scope_source") == "qq_friends"),
                    # Selected and feed-based private replies use the same anchored send contract.
                    int(cid.startswith("qq:private:") and contact.get("scope_source") != "qq_friends"),
                    self.memory_account if cid.startswith("qq:private:") else None,
                    int(handoff), owner["message_id"] if owner is not None else None,
                ),
            )
            db.execute(
                "UPDATE sessions SET phase='thinking',due_at=NULL WHERE contact_id=?",
                (cid,),
            )
            return dict(
                db.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone()
            )

    def install_plan(self, job, plan, review):
        cid, identifier = job["contact_id"], job["id"]
        action = plan["action"]
        if action == "ignore":
            status, phase, due = "ignored", "concluded", None
        elif action == "defer":
            status, phase, due = (
                "deferred",
                "deferred",
                time.time() + plan["recheck_after_sec"],
            )
        else:
            status, phase = (
                ("preview", "review") if review else ("scheduled", "scheduled")
            )
            due = None if review else time.time() + plan["initial_delay_sec"]
        with self.db() as db:
            updated = db.execute(
                """UPDATE jobs SET action=?,reason=?,next_state=?,reply=?,status=?,initial_delay_sec=?,due_at=?
                 WHERE id=? AND status='generating' AND revision=(SELECT revision FROM sessions WHERE contact_id=?)""",
                (
                    action,
                    plan["reason"],
                    plan["next_state"],
                    "\n".join(b["text"] for b in plan["bubbles"]),
                    status,
                    plan["initial_delay_sec"],
                    due,
                    identifier,
                    cid,
                ),
            ).rowcount
            if not updated:
                # Keep a late result visible as a cancelled draft. Never install its timers.
                if db.execute(
                    "UPDATE jobs SET action=?,reason=?,reply=?,next_state=? WHERE id=? AND status='cancelled' AND action IS NULL",
                    (
                        action,
                        plan["reason"],
                        "\n".join(b["text"] for b in plan["bubbles"]),
                        plan["next_state"],
                        identifier,
                    ),
                ).rowcount:
                    self._insert_bubbles(db, job, plan, "cancelled")
                return False
            self._insert_bubbles(db, job, plan, "pending")
            db.execute(
                "UPDATE sessions SET phase=?,due_at=?,next_state=? WHERE contact_id=?",
                (phase, due, plan["next_state"], cid),
            )
            return True

    @staticmethod
    def _insert_bubbles(db, job, plan, state):
        for seq, bubble in enumerate(plan["bubbles"]):
            rid = job["request_id"] if seq == 0 else f"{job['request_id']}_{seq}"
            db.execute(
                "INSERT INTO bubbles(job_id,seq,text,gap_sec,request_id,status) VALUES(?,?,?,?,?,?)",
                (job["id"], seq, bubble["text"], bubble["gap_sec"], rid, state),
            )

    def approve(self, identifier):
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE id=? AND status='preview'", (identifier,)
            ).fetchone()
            if not row:
                raise ValueError("草稿已过期、已批准或已取消")
            due = time.time() + row["initial_delay_sec"]
            if not db.execute(
                """UPDATE sessions SET phase='scheduled',due_at=? WHERE contact_id=? AND revision=?""",
                (due, row["contact_id"], row["revision"]),
            ).rowcount:
                raise ValueError("会话已更新，这条草稿已经过期")
            db.execute(
                "UPDATE jobs SET status='scheduled',due_at=? WHERE id=?",
                (due, identifier),
            )

    def due_job(self, cid):
        with self.db() as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE contact_id=? AND status='scheduled' AND due_at<=? ORDER BY created LIMIT 1",
                (cid, time.time()),
            ).fetchone()
            return row[0] if row else None

    def pending_notice_checks(self):
        """Only legacy, definitely unsent plans made entirely from placeholders."""
        with self.db() as db:
            return [dict(row) for row in db.execute(
                """SELECT id,contact_id,message_ids FROM jobs
                   WHERE status='blocked_before_send' AND qq_private_scope=1 AND memory_account=?
                   AND incoming LIKE '%［非文字消息，内容无法读取］%'
                   AND NOT EXISTS (SELECT 1 FROM bubbles WHERE job_id=jobs.id
                                   AND status NOT IN ('blocked_before_send','cancelled'))""",
                (self.memory_account,))]

    def retire_notice_plan(self, jid):
        with self.db() as db:
            changed = db.execute(
                """UPDATE jobs SET status='cancelled',due_at=NULL,
                       error='已核对为 QQ 空记录或游戏中心服务卡片，取消旧回复。原记录：' || COALESCE(error,'')
                   WHERE id=? AND memory_account=? AND status='blocked_before_send'""",
                (jid, self.memory_account)).rowcount
            if changed:
                db.execute("""UPDATE bubbles SET status='cancelled' WHERE job_id=?
                              AND status='blocked_before_send'""", (jid,))

    def latest_blocked_job(self, cid):
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE contact_id=? AND status='blocked_before_send' ORDER BY rowid DESC LIMIT 1",
                (cid,),
            ).fetchone()
            return dict(row) if row else None

    def finish_lock_recovery(self, jid, superseded):
        with self.db() as db:
            if superseded:
                db.execute("""UPDATE bubbles SET status='cancelled' WHERE job_id=? AND status='blocked_before_send'
                              AND EXISTS(SELECT 1 FROM jobs WHERE id=? AND status='blocked_before_send')""", (jid, jid))
                db.execute("""UPDATE jobs SET status='cancelled',error=?,due_at=NULL
                              WHERE id=? AND status='blocked_before_send'""", (QQ_SUPERSEDED, jid))
            db.execute("UPDATE jobs SET qq_lock_recovery=0 WHERE id=?", (jid,))

    def retry_anchor(self, job):
        # Older jobs lack a watermark. Their original input rows still identify
        # the exact position in this contact's durable inbox.
        with self.db() as db:
            if job["inbox_watermark"] is None:
                row = db.execute(
                    "SELECT rowid,message_id,timestamp,source_table,source_order FROM inbox WHERE contact_id=? AND state=? ORDER BY rowid DESC LIMIT 1",
                    (job["contact_id"], job["id"]),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT rowid,message_id,timestamp,source_table,source_order FROM inbox WHERE contact_id=? AND rowid=?",
                    (job["contact_id"], job["inbox_watermark"]),
                ).fetchone()
            return dict(row) if row else None

    def claim_blocked_bubble(self, job, anchor):
        """Atomically select only the proven unsent bubble, retaining its ID and text."""
        cid, jid = job["contact_id"], job["id"]
        with self.db() as db:
            current = db.execute("SELECT status,error FROM jobs WHERE id=?", (jid,)).fetchone()
            if current[0] == "cancelled":
                return None
            if current[0] != "blocked_before_send":
                raise ValueError("仅可恢复已明确未发的气泡")
            stale = db.execute(
                "SELECT 1 FROM jobs WHERE contact_id=? AND rowid>(SELECT rowid FROM jobs WHERE id=?) LIMIT 1",
                (cid, jid)).fetchone() or any(
                    follows(r, anchor) for r in db.execute("""SELECT rowid,timestamp,source_order,source_table
                    FROM inbox WHERE contact_id=? AND rowid>? AND state!='bot'""", (cid, anchor["rowid"])))
            if stale:
                db.execute("UPDATE bubbles SET status='cancelled' WHERE job_id=? AND status='blocked_before_send'", (jid,))
                db.execute(
                    "UPDATE jobs SET status='cancelled',error='已有更新的会话记录' WHERE id=?",
                    (jid,),
                )
                return None
            rows = db.execute(
                "SELECT * FROM bubbles WHERE job_id=? AND status='blocked_before_send'", (jid,)
            ).fetchall()
            if len(rows) != 1:
                raise ValueError("缺少唯一的未发气泡记录")
            bubble = dict(rows[0])
            # Window errors are stored as the raw issue or a label followed by （issue）.
            # Only resume the never-claimed tail of this still-current plan.
            error = current["error"] or ""
            window_block = any(error == code or error.endswith(f"（{code}）")
                               for code in QQ_RETRYABLE_WINDOW_ERRORS)
            if (cid.startswith("qq:private:") and job.get("qq_private_scope")
                    and (job.get("blocked_phase") == "draft_wait" or window_block)):
                db.execute("""UPDATE bubbles SET status='pending'
                              WHERE job_id=? AND seq>? AND status='cancelled'
                              AND sent_at IS NULL AND settled_at IS NULL""", (jid, bubble["seq"]))
            db.execute(
                "UPDATE bubbles SET status='sending',sent_at=?,settled_at=NULL WHERE request_id=?",
                (time.time(), bubble["request_id"]),
            )
            db.execute(
                """UPDATE jobs SET status='sending',error='',revision=(SELECT revision FROM sessions WHERE contact_id=?)
                   WHERE id=?""",
                (cid, jid),
            )
            return bubble

    def claim(self, job_id):
        with self.db() as db:
            row = db.execute(
                """SELECT b.* FROM jobs j JOIN sessions s USING(contact_id) JOIN bubbles b ON b.job_id=j.id
                WHERE j.id=? AND j.revision=s.revision AND j.status='scheduled' AND j.due_at<=?
                AND b.status='pending' ORDER BY b.seq LIMIT 1""",
                (job_id, time.time()),
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE bubbles SET status='sending',sent_at=? WHERE request_id=?",
                (time.time(), row["request_id"]),
            )
            db.execute(
                "UPDATE jobs SET status='sending',due_at=NULL WHERE id=?", (job_id,)
            )
            return dict(row)

    def retry_qq_before_send(self, job, bubble):
        """Requeue an unsubmitted bubble under the same ID, yielding the desktop to other conversations."""
        with self.db() as db:
            row = db.execute("""SELECT b.qq_busy_retries,s.revision FROM bubbles b
                JOIN jobs j ON j.id=b.job_id JOIN sessions s ON s.contact_id=j.contact_id
                WHERE j.id=? AND b.request_id=? AND j.status='sending' AND b.status='sending'""",
                (job["id"], bubble["request_id"])).fetchone()
            if not row or row["revision"] != job["revision"]:
                return "cancelled"
            attempt = row["qq_busy_retries"]
            if attempt >= len(QQ_BUSY_RETRY_DELAYS):
                return "blocked_before_send"
            due = time.time() + QQ_BUSY_RETRY_DELAYS[attempt]
            db.execute("""UPDATE bubbles SET status='pending',sent_at=NULL,qq_busy_retries=qq_busy_retries+1
                          WHERE request_id=?""", (bubble["request_id"],))
            db.execute("UPDATE jobs SET status='scheduled',error='',due_at=? WHERE id=?", (due, job["id"]))
            db.execute("UPDATE sessions SET phase='scheduled',due_at=? WHERE contact_id=?", (due, job["contact_id"]))
            return "scheduled"

    def settle(self, job, bubble, status, error="", confirmed=()):
        cid, jid = job["contact_id"], job["id"]
        with self.db() as db:
            self._ensure(db, cid)
            db.execute(
                "UPDATE bubbles SET status=?,settled_at=COALESCE(settled_at,?) WHERE request_id=?",
                (status, time.time(), bubble["request_id"]),
            )
            due = None
            receipts = []
            if status in ("sent_confirmed", "observed"):
                stamp = time.time()
                receipts = [m for m in confirmed if m.get("message_id")]
                for receipt in receipts:
                    mid = str(receipt["message_id"])
                    sent_time = receipt.get("timestamp")
                    if type(sent_time) not in (int, float):
                        sent_time = (bubble.get("sent_at") if cid.startswith("wechat:") else None) or stamp
                    order, table = native_order(receipt)
                    db.execute(
                        """INSERT INTO inbox
                           (contact_id,message_id,text,sender,timestamp,received,state,source_account,source_order,source_table)
                           VALUES(?,?,?,?,?,?,'bot',?,?,?) ON CONFLICT(contact_id,message_id)
                           DO UPDATE SET state='bot',source_account=COALESCE(inbox.source_account,excluded.source_account),
                               source_order=COALESCE(inbox.source_order,excluded.source_order),
                               source_table=COALESCE(inbox.source_table,excluded.source_table)""",
                        (cid, mid, bubble["text"], "", sent_time, stamp, job.get("memory_account"), order, table),
                    )
                if job.get("handoff_manual_id"):
                    db.execute("""UPDATE inbox SET state='manual_done' WHERE contact_id=? AND message_id=?
                                  AND source_account IS ? AND state='manual'""",
                               (cid, job["handoff_manual_id"], job.get("memory_account")))
                if cid.startswith("wechat:") and receipts:
                    existing = db.execute("SELECT timestamp FROM inbox WHERE contact_id=? AND message_id=?",
                                          (cid, str(receipts[0]["message_id"]))).fetchone()
                    stamp = existing[0]
                self._record(
                    db,
                    cid,
                    "assistant",
                    bubble["text"],
                    stamp,
                    str(receipts[0]["message_id"]) if receipts else bubble["request_id"],
                    account=job.get("memory_account"),
                )
                following = db.execute(
                    "SELECT gap_sec FROM bubbles WHERE job_id=? AND status='pending' ORDER BY seq LIMIT 1",
                    (jid,),
                ).fetchone()
                current = db.execute(
                    "SELECT revision FROM sessions WHERE contact_id=?", (cid,)
                ).fetchone()[0]
                if following and current == job["revision"]:
                    status, phase, due = (
                        "scheduled",
                        "scheduled",
                        time.time() + following[0],
                    )
                else:
                    incomplete = db.execute(
                        "SELECT 1 FROM bubbles WHERE job_id=? AND status NOT IN ('sent_confirmed','observed') LIMIT 1",
                        (jid,),
                    ).fetchone()
                    if incomplete:
                        status = "cancelled"
                    phase = "idle" if current == job["revision"] else None
            else:
                phase = "error"
                if status == "cancelled":
                    phase = "idle"
                elif status == "blocked_before_send" and cid.startswith("qq:") and error == QQ_SEND_BUSY:
                    phase = "idle"
                elif status == "blocked_before_send" and cid.startswith("qq:private:"):
                    editor_block = QQ_EDITOR_BLOCKS.get(error.partition(":")[0])
                    if editor_block:
                        phase = editor_block[0]
                db.execute(
                    "UPDATE bubbles SET status='cancelled' WHERE job_id=? AND status='pending'",
                    (jid,),
                )
            db.execute(
                "UPDATE jobs SET status=?,error=?,due_at=? WHERE id=?",
                (status, error, due, jid),
            )
            if phase:
                db.execute(
                    "UPDATE sessions SET phase=?,due_at=? WHERE contact_id=? AND revision=?",
                    (phase, due, cid, job["revision"]),
                )
            elif receipts:
                # A late exact receipt can prove that a previously observed self row was the bot.
                session = db.execute("SELECT phase FROM sessions WHERE contact_id=?", (cid,)).fetchone()
                if session and session[0] == "manual_wait":
                    self._set_wait(db, cid, job.get("memory_account"))

    def update_job(self, identifier, status, reply=None, error=""):
        with self.db() as db:
            db.execute(
                "UPDATE jobs SET status=?,reply=COALESCE(?,reply),error=? WHERE id=?",
                (status, reply, error, identifier),
            )

    def fail_generation(self, job, error):
        """A planner failure affects only its current revision and never blocks later observations."""
        with self.db() as db:
            changed = db.execute(
                """UPDATE jobs SET status='failed',error=?,due_at=NULL
                   WHERE id=? AND status='generating'
                   AND revision=(SELECT revision FROM sessions WHERE contact_id=?)""",
                (error, job["id"], job["contact_id"]),
            ).rowcount
            if changed:
                db.execute("UPDATE sessions SET phase='idle',due_at=NULL WHERE contact_id=?", (job["contact_id"],))
            return bool(changed)

    @staticmethod
    def _pause_held(db, cid):
        db.execute("""INSERT INTO memory(contact_id,role,content,timestamp,message_id,source_sender)
            SELECT contact_id,CASE state WHEN 'receipt_self' THEN 'assistant' ELSE 'user' END,
            text,timestamp,message_id,sender FROM inbox WHERE contact_id=?
            AND state IN ('receipt_peer','receipt_self') ORDER BY timestamp,source_order,rowid""", (cid,))
        db.execute("UPDATE inbox SET state='paused' WHERE contact_id=? AND state IN ('receipt_peer','receipt_self')", (cid,))

    def discard_pending(self, *, discard_held=False):
        with self.db() as db:
            for row in db.execute("SELECT contact_id FROM sessions").fetchall():
                self._invalidate(db, row[0], "工作台已暂停", "idle")
                if discard_held:
                    self._pause_held(db, row[0])
            db.execute("UPDATE inbox SET state='paused' WHERE state='pending'")

    def uncertain_contacts(self):
        with self.db() as db:
            return {
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT contact_id FROM jobs WHERE status='unknown'"
                )
            }
