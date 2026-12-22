"""使用 SQLite 保存生活业务记录。"""

import json
import sqlite3
from datetime import timedelta
from pathlib import Path


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS records (category TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(category, id))")
        self.db.execute("CREATE INDEX IF NOT EXISTS plan_status ON records(json_extract(data,'$.status')) WHERE category='plan'")
        self.db.execute("CREATE INDEX IF NOT EXISTS receipt_session ON records(json_extract(data,'$.session')) WHERE category='share_receipt'")
        self.db.execute("CREATE INDEX IF NOT EXISTS encounter_time ON records(json_extract(data,'$.occurred_at')) "
                        "WHERE category='experience' AND json_extract(data,'$.details.互动') IS NOT NULL")
        self.db.commit()

    def get(self, category: str, record_id: str) -> dict:
        row = self.db.execute("SELECT data FROM records WHERE category=? AND id=?", (category, record_id)).fetchone()
        if row is None:
            raise ValueError(f"找不到{category}记录：{record_id}")
        return json.loads(row[0])

    def find(self, category: str, record_id: str) -> dict | None:
        row = self.db.execute("SELECT data FROM records WHERE category=? AND id=?", (category, record_id)).fetchone()
        return json.loads(row[0]) if row else None

    def all(self, category: str, *, omit: tuple[str, ...] = ()) -> list[dict]:
        expression = "json_remove(data," + ",".join("?" for _ in omit) + ")" if omit else "data"
        rows = self.db.execute(f"SELECT {expression} FROM records WHERE category=? ORDER BY rowid",
                               (*("$." + key for key in omit), category)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def plans_in(self, *statuses):
        marks = ",".join("?" for _ in statuses)
        rows = self.db.execute("SELECT data FROM records WHERE category='plan' "
                               f"AND json_extract(data,'$.status') IN ({marks}) ORDER BY rowid", statuses)
        return [json.loads(data) for data, in rows]

    def continuation_plans(self):
        rows = self.db.execute("""
            SELECT json_remove(data,'$.changes') FROM records WHERE category='plan'
              AND json_extract(data,'$.continuation_id') != ''
        """)
        return [json.loads(data) for data, in rows]

    def session_receipts(self, session):
        rows = self.db.execute("SELECT data FROM records WHERE category='share_receipt' "
                               "AND json_extract(data,'$.session')=? ORDER BY rowid", (session,))
        return [json.loads(data) for data, in rows]

    def pending_receipts(self):
        """待核对或待结算的回执。各步骤仍按最新状态决定是否处理。"""
        rows = self.db.execute("""
            SELECT data FROM records WHERE category='share_receipt' AND (
                json_extract(data,'$.outcome') IN ('MaiBot 已受理','待核对')
                OR (json_extract(data,'$.sent_at') IS NOT NULL AND NOT coalesce(json_extract(data,'$.settled'),0))
            ) ORDER BY rowid
        """)
        return [json.loads(data) for data, in rows]

    def experiences_since(self, start):
        # 先按日期粗筛，留出跨时区余量。精确窗口和聊天可见性由调用方判断。
        rows = self.db.execute("SELECT data FROM records WHERE category='experience' "
                               "AND json_extract(data,'$.occurred_at') >= ? ORDER BY rowid", (start,))
        return [json.loads(data) for data, in rows]

    moment_window = 40

    def shared_moments(self, session=None, limit=4, *, user=None):
        """只读最近共同经历，聊天按原会话取，管理页可查看全部会话。"""
        scope = "" if session is None else " AND json_extract(data, '$.session_id')=?"
        args = [session] if session is not None else []
        if user is not None:
            scope += " AND json_extract(data, '$.details.共同经历')=?"
            args.append(user)
        rows = self.db.execute(
            "SELECT json_remove(data, '$.history') FROM records WHERE category='experience' "
            "AND json_extract(data, '$.details.共同经历') IS NOT NULL" + scope +
            " ORDER BY json_extract(data, '$.occurred_at') DESC, rowid DESC LIMIT ?",
            (*args, limit))
        return [json.loads(row[0]) for row in rows]

    def recent_life(self, session):
        """日常背景与聊天共同经历分开取，避免大量旧梗占满最近的生活。"""
        rows = self.db.execute("""
            SELECT data FROM records WHERE category='experience'
              AND json_extract(data,'$.session_id') IN ('',?)
              AND json_extract(data,'$.details.共同经历') IS NULL
            ORDER BY json_extract(data,'$.occurred_at') DESC, rowid DESC LIMIT 12
        """, (session,))
        return [json.loads(row[0]) for row in rows]

    circle_window = timedelta(days=90)
    circle_limit = 24

    def encounters(self, session, before, place="", place_id="", *, familiar=False):
        """按相遇的源经历分人。同地只接原会话，追问时也可取公开生活。"""
        rows = self.db.execute("""
            WITH recent AS (
            SELECT data, rowid AS seq, json_extract(data,'$.occurred_at') AS at,
                   row_number() OVER (PARTITION BY json_extract(data,'$.session_id'),
                       coalesce(json_extract(data,'$.circle_id'), id)
                       ORDER BY json_extract(data,'$.occurred_at') DESC, rowid DESC) AS rank
            FROM records INDEXED BY encounter_time WHERE category='experience'
              AND json_extract(data,'$.source')='simulated'
              AND json_extract(data,'$.session_id') IN (?,?)
              AND json_extract(data,'$.details.共同经历') IS NULL
              AND (?='' OR CASE WHEN json_extract(data,'$.place_id') IS NOT NULL
                            THEN json_extract(data,'$.place_id')=? ELSE json_extract(data,'$.details.地点')=? END)
              AND json_extract(data,'$.occurred_at') BETWEEN ? AND ?
              AND (json_extract(data,'$.circle_id') IS NOT NULL OR (?=0 AND json_extract(data,'$.occurred_at')>=?))
              AND json_extract(data,'$.details.遇见的人') IS NOT NULL
              AND json_extract(data,'$.details.互动') IS NOT NULL
            )
            SELECT json_remove(data,'$.history') FROM recent WHERE rank=1 ORDER BY at DESC, seq DESC LIMIT ?
        """, (session, session if place else "", place, place_id, place, (before - self.circle_window).isoformat(),
              before.isoformat(), familiar, (before - timedelta(days=7)).isoformat(), self.circle_limit))
        return [json.loads(data) for data, in rows]

    def moment_titles(self, session, user, group):
        """只读当前会话的检索字段。群内个人片段限定发言人，全群共同参与的才共享。"""
        return self.db.execute("""
            SELECT id, json_extract(data,'$.summary'), json_extract(data,'$.details.关联词'),
                   json_extract(data,'$.details.共同笑点'), json_extract(data,'$.details.共同经历'),
                   json_extract(data,'$.importance'), json_extract(data,'$.replayed_at')
            FROM records WHERE category='experience' AND json_extract(data,'$.session_id')=?
              AND json_extract(data,'$.details.共同经历') IS NOT NULL
              AND (json_extract(data,'$.details.群聊') IS NOT NULL)=?
              AND (json_extract(data,'$.details.共同经历')=? OR (? AND json_extract(data,'$.details.群聊')='全群')
                   OR (?='' AND NOT ?))
            ORDER BY COALESCE(json_extract(data,'$.replayed_at'), json_extract(data,'$.occurred_at')) DESC, rowid DESC
        """, (session, group, str(user), group, str(user), group))

    def count(self, category: str) -> int:
        return self.db.execute("SELECT count(*) FROM records WHERE category=?", (category,)).fetchone()[0]

    def page(self, category: str, page: int = 1, size: int = 20, *, omit: tuple[str, ...] = (), time_field: str = "retrieved_at") -> dict:
        total = self.count(category)
        pages = max(1, (total + size - 1) // size)
        page = min(pages, max(1, page))
        expression = "json_remove(data," + ",".join("?" for _ in omit) + ")" if omit else "data"
        rows = self.db.execute(f"SELECT {expression} FROM records WHERE category=? ORDER BY json_extract(data,?) DESC, rowid DESC LIMIT ? OFFSET ?",
                               (*("$." + key for key in omit), category, "$." + time_field, size, (page - 1) * size)).fetchall()
        return {"items": [json.loads(row[0]) for row in rows], "page": page, "pages": pages, "total": total}

    def put(self, category: str, record: dict) -> dict:
        self.db.execute("INSERT INTO records(category,id,data) VALUES(?,?,?) ON CONFLICT(category,id) DO UPDATE SET data=excluded.data", (category, record["id"], json.dumps(record, ensure_ascii=False)))
        return record

    def close(self):
        self.db.close()

    def delete(self, category: str, record_id: str):
        self.db.execute("DELETE FROM records WHERE category=? AND id=?", (category, record_id))
