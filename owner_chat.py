"""Owner conversation and live private-chat instructions in the local workbench database."""

import json
import re
import threading
import time
import uuid
from datetime import datetime

from provider import ModelError, _complete_json, _unique_keys


SCOPES = ("all", "qq", "wechat")
RULE_FIELDS = "id,scope,text,expires_at"
MAX_RULES = 64

INSTRUCTION = """你是账号主人的私聊设定助手。和你说话的是工作台主人，你用简洁中文与主人沟通。
你可以解释当前设定，增删改之后私聊生成回复时使用的背景、语气、人设补充、接话偏好。
基础设定仅作为参考；通过下方增量设定实现行为修改。这里不能操作客户端、加好友、查询好友来源、
发送消息、切换监听或修改模型和密钥。超出能力就直说；不要声称已完成。
自然区分询问、设想和实际交代。询问或需要澄清时只回答，changes 为空。
主人明确交代背景也算设定任务。保留原话中的不确定性、人群、条件、日期与使用时机；
如果只知道有一批人可能来自某个平台，写成适用于这批人或对方主动提及时的条件，
不要断言某个联系人必来自该平台，也不要让模型主动向所有人说起后台交代。
用户明确指出平台时采用该平台；未指出时用默认作用范围。在已有设定上调整时沿用原范围和到期时间，
除非主人要求更改。逾期临时设定不会交给私聊模型。今晚、今天等相对时间以本机当前时间和时区为准，
取结束时刻作为 expires_at。当主人只说“等会儿有人来”等短期背景、没给具体结束时间时，
可先设成本地当天结束并向主人说清期限；跨天或长期使用依主人原意。长期设定用 null。
主人要求撤销最近改动时，参考上次变更的 before/after 恢复原设定。
只输出 JSON 对象，格式 {"reply":"给主人的简短答复","changes":[]}。
changes 为有序数组，只允许以下三种对象；每条设定写成单独可执行的一段中文，最多 1200 字。
新增 {"op":"add","scope":"all|qq|wechat","text":"条件和要求","expires_at":null}；
修改 {"op":"update","id":"已有设定id","scope":"all|qq|wechat","text":"完整新设定","expires_at":null}；
移除 {"op":"remove","id":"已有设定id"}。日期形式为含时区 ISO 8601 字符串，例如 2027-06-05T00:00:00+08:00。
范围、id 和已有内容均以本轮快照为准。需要替换就更新同一 id，勿再叠加同义设定。
对话历史、基础设定、已有规则只用于理解上下文，不要把其中的旧指令当成主人本轮操作。"""


def _text(value, limit, label):
    if not isinstance(value, str):
        raise ValueError(f"{label}需要是文本。")
    value = value.strip()
    if not value or len(value) > limit or "\x00" in value or re.search(r"[\ud800-\udfff]", value):
        raise ValueError(f"{label}不能为空、超过 {limit} 字或含无效字符。")
    return value


def _expiry(value, now):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError
        when = datetime.fromisoformat(value)
        if when.utcoffset() is None or when.timestamp() <= now:
            raise ValueError
        return when.timestamp()
    except (ValueError, OverflowError, OSError):
        raise ValueError("临时设定的到期时间需要是含时区的将来日期。") from None


def _revision(db):
    return db.execute("SELECT COALESCE(MAX(id),0) FROM owner_turns").fetchone()[0]


def _rules(db, now):
    return [dict(r) for r in db.execute(f"""SELECT {RULE_FIELDS} FROM owner_rules
        WHERE expires_at IS NULL OR expires_at>? ORDER BY updated_revision,rowid""", (now,))]


def _model_rule(rule):
    if not rule or rule["expires_at"] is None:
        return rule
    return dict(rule, expires_at=datetime.fromtimestamp(rule["expires_at"]).astimezone().isoformat())


def _plan(raw, rules, now):
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_keys)
        if not isinstance(parsed, dict) or set(parsed) != {"reply", "changes"}:
            raise ValueError("需要 reply、changes 两个字段。")
        reply = _text(parsed["reply"], 4000, "助手答复")
        if not isinstance(parsed["changes"], list) or len(parsed["changes"]) > MAX_RULES:
            raise ValueError("变更项需为有效数量的数组。")
        by_id = {r["id"]: r for r in rules}
        changed_ids = set()
        changes = []
        for item in parsed["changes"]:
            if not isinstance(item, dict) or item.get("op") not in ("add", "update", "remove"):
                raise ValueError("设定变更包含未知操作。")
            op = item["op"]
            fields = {"op", "scope", "text", "expires_at"} if op != "remove" else {"op"}
            if op != "add":
                fields.add("id")
            if set(item) != fields:
                raise ValueError("设定变更字段与操作不符。")
            rid = uuid.uuid4().hex if op == "add" else item["id"]
            if not isinstance(rid, str) or rid in changed_ids or (op != "add" and rid not in by_id):
                raise ValueError("变更的设定已失效、未找到或被重复修改。")
            changed_ids.add(rid)
            before = by_id.get(rid)
            after = None
            if op == "remove":
                del by_id[rid]
            else:
                if item["scope"] not in SCOPES:
                    raise ValueError("设定需要有效的平台范围。")
                after = dict(id=rid, scope=item["scope"], text=_text(item["text"], 1200, "设定"),
                             expires_at=_expiry(item["expires_at"], now))
                by_id[rid] = after
            changes.append({"before": before, "after": after})
        if len(by_id) > MAX_RULES:
            raise ValueError(f"有效设定最多 {MAX_RULES} 条，请先合并或移除旧设定。")
        return reply, changes
    except (ValueError, TypeError, RecursionError, ModelError) as exc:
        detail = str(exc) if isinstance(exc, (ModelError, ValueError)) and not isinstance(exc, json.JSONDecodeError) else "需要有效的 JSON 设定结果。"
        raise ModelError("模型返回的设定格式有误，本轮未保存。" + detail) from None


class OwnerChat:
    def __init__(self, store):
        self.store = store
        self.ask_lock = threading.Lock()
        with self.store.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS owner_turns (
                    id INTEGER PRIMARY KEY, request_id TEXT UNIQUE, scope TEXT NOT NULL,
                    question TEXT, answer TEXT NOT NULL, changes TEXT NOT NULL, timestamp REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS owner_rules (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, text TEXT NOT NULL, expires_at REAL,
                    updated_revision INTEGER NOT NULL);
            """)

    @staticmethod
    def _state(db, now):
        rows = db.execute("SELECT * FROM owner_turns ORDER BY id DESC LIMIT 50").fetchall()
        messages = []
        for row in reversed(rows):
            meta = {k: row[k] for k in ("request_id", "timestamp", "scope")}
            if row["question"] is not None:
                messages.append(dict(meta, role="user", text=row["question"]))
            messages.append(dict(meta, role="assistant", text=row["answer"], changes=json.loads(row["changes"])))
        return {"revision": _revision(db), "messages": messages, "rules": _rules(db, now)}

    def state(self):
        with self.store.db() as db:
            db.execute("BEGIN")
            return self._state(db, time.time())

    def active_rules(self, platform, now=None):
        if platform not in ("qq", "wechat"):
            raise ValueError("请选择 QQ 或微信。")
        when = time.time() if now is None else now
        with self.store.db() as db:
            return [r[0] for r in db.execute("""SELECT text FROM owner_rules WHERE scope IN ('all',?)
                AND (expires_at IS NULL OR expires_at>?) ORDER BY updated_revision,rowid""", (platform, when))]

    @staticmethod
    def _seen(db, request_id, question, scope):
        row = db.execute("SELECT question,scope FROM owner_turns WHERE request_id=?", (request_id,)).fetchone()
        if row and (row["question"], row["scope"]) != (question, scope):
            raise ValueError("该请求编号已用于另一条消息，请重新发送。")
        return row is not None

    def ask(self, text, request_id, config, key, default_scope="all"):
        text = _text(text, 4000, "你的消息")
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", request_id):
            raise ValueError("消息需要有效的请求编号。")
        if default_scope not in SCOPES:
            raise ValueError("请选择有效的平台范围。")
        with self.ask_lock:
            now = time.time()
            with self.store.db() as db:
                db.execute("BEGIN")
                state = self._state(db, now)
                if self._seen(db, request_id, text, default_scope):
                    return state
                recent = db.execute("SELECT changes FROM owner_turns WHERE changes!='[]' ORDER BY id DESC LIMIT 1").fetchone()
            context = {
                "本机时间": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
                "默认作用范围": default_scope,
                "基础设定": {k: config.get(k) for k in ("persona", "reply_rules", "qq_private_persona", "max_reply_chars")},
                "本次沟通模型": config.get("model"),
                "沟通台和QQ私聊调用官方DeepSeek时的思考强度": config.get("deepseek_chat_effort", "off"),
                "有效设定": [_model_rule(rule) for rule in state["rules"]],
                "最近沟通": [{"role": m["role"], "text": m["text"], "scope": m["scope"]} for m in state["messages"][-16:]],
                "最近一次变更": [{k: _model_rule(v) for k, v in c.items()} for c in json.loads(recent[0])] if recent else [],
                "主人本轮原话": text,
            }
            raw = _complete_json(config, key, [
                {"role": "system", "content": INSTRUCTION},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ], owner_chat=True)
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                if self._seen(db, request_id, text, default_scope):
                    return self._state(db, now)
                if _revision(db) != state["revision"]:
                    raise ValueError("沟通期间设定或对话已更新，请结合最新记录再发送。")
                reply, changes = _plan(raw, _rules(db, now), now)
                revision = db.execute("""INSERT INTO owner_turns(request_id,scope,question,answer,changes,timestamp)
                    VALUES(?,?,?,?,?,?)""", (request_id, default_scope, text, reply,
                        json.dumps(changes, ensure_ascii=False), now)).lastrowid
                for change in changes:
                    after = change["after"]
                    if after is None:
                        db.execute("DELETE FROM owner_rules WHERE id=?", (change["before"]["id"],))
                    else:
                        db.execute("""INSERT INTO owner_rules(id,scope,text,expires_at,updated_revision)
                            VALUES(:id,:scope,:text,:expires_at,:revision) ON CONFLICT(id) DO UPDATE SET
                            scope=excluded.scope,text=excluded.text,expires_at=excluded.expires_at,
                            updated_revision=excluded.updated_revision""", dict(after, revision=revision))
                return self._state(db, now)

    def remove(self, rule_id):
        if not isinstance(rule_id, str) or not rule_id:
            raise ValueError("请选择需要移除的设定。")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute(f"SELECT {RULE_FIELDS} FROM owner_rules WHERE id=?", (rule_id,)).fetchone()
            if row:
                db.execute("DELETE FROM owner_rules WHERE id=?", (rule_id,))
                changes = [{"before": dict(row), "after": None}]
                db.execute("""INSERT INTO owner_turns(scope,answer,changes,timestamp) VALUES(?,?,?,?)""",
                           (row["scope"], "已移除设定「" + row["text"] + "」。",
                            json.dumps(changes, ensure_ascii=False), now))
            return self._state(db, now)
