"""聊天工具只返回当前需要的字段，保留记录编号供进一步查询。"""

import json
from datetime import timedelta
from functools import wraps

from ..core.engine import public_plan

# 留出外层 success、content 及省略说明的空间。
TARGET = 2000
LIMIT = 2900
PLAN = ("id", "title", "start", "end", "status", "location", "kind")
EVENT = ("id", "summary", "occurred_at", "source")
GOAL = ("id", "title", "status", "completed_sessions", "target_sessions")
RELATION = ("familiarity", "trust", "closeness", "boundary", "unresolved")
IMPORTANT = ("id", "status", "success", "instruction", "model_error_receipt", "message", "error",
             "action", "title", "start", "end", "location", "source", "summary", "memory")


def size(value):
    return len(json.dumps(value, ensure_ascii=False))


def fields(row, keys, length=100):
    result = {}
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            result[key] = value[:length] + "…" if isinstance(value, str) and len(value) > length else value
    return result


def compact(value, length, count):
    if isinstance(value, str):
        return value[:length] + "…" if len(value) > length else value
    if isinstance(value, list):
        return [compact(v, length, count) for v in value[:count]]
    if isinstance(value, dict):
        return {k: compact(v, length, count) for k, v in value.items()
                if k not in {"history", "changes", "outline_history"}}
    return value


def bounded(value):
    """已执行的操作只缩短回执，不要求模型重复执行。"""
    if size(value) <= LIMIT:
        return value
    for length, count in ((240, 4), (120, 2), (80, 1)):
        small = compact(value, length, count)
        if size(small) <= LIMIT - 100:
            if isinstance(small, list):
                return {"items": small, "remaining": len(value) - len(small), "部分省略": True}
            if isinstance(small, dict):
                return {**small, "部分省略": True}
            return small
    # 宽字典也可能超限，优先保留操作回执和编号。
    result = {"部分省略": True}
    if isinstance(small, dict):
        for key in dict.fromkeys((*IMPORTANT, *small)):
            if key in small and size({**result, key: small[key]}) <= LIMIT:
                result[key] = small[key]
    return result


def book_page(result, page_size, *, key="items"):
    """先缩短预览，保留整页条目、章节序号与书籍编号。"""
    total = result.get("total", result.get("total_books"))
    if (result["page"] + 1) * page_size < total:
        result["next_page"] = result["page"] + 1
    for length in (180, 100, 60, 30, 12):
        if size(result) <= LIMIT:
            break
        for row in result[key]:
            for name, value in row.items():
                if name not in {"id", "book_id"} and isinstance(value, str) and len(value) > length:
                    row[name] = value[:length] + "…"
    return result


def web_excerpt(record, offset):
    """正文按原文位置续读，给来源、时间和 JSON 转义预留空间。"""
    text = record["content"]
    offset = min(max(offset, 0), len(text))
    result = {**record, "title": (record.get("title") or "")[:160], "offset": offset, "total": len(text)}
    end = min(offset + 1800, len(text))
    result.update(content=text[offset:end], next_offset=end)
    if size({**result, "content": ""}) > LIMIT - 200:
        result["url"] = record["url"][:240] + "…"
    while size(result) > LIMIT and end > offset:
        end = offset + (end - offset) // 2
        result.update(content=text[offset:end], next_offset=end)
    if end == len(text):
        result.pop("next_offset")
    return result


def bounded_tool(function):
    @wraps(function)
    async def invoke(*args, **kwargs):
        return bounded(await function(*args, **kwargs))
    return invoke


def page(rows, keys, count, offset):
    items = []
    for row in rows[offset:offset + count]:
        item = fields(row, keys)
        if items and size([*items, item]) > TARGET:
            break
        items.append(item)
    end = offset + len(items)
    if not offset and end == len(rows):
        return items
    result = {"items": items, "total": len(rows), "remaining": max(0, len(rows) - end)}
    if end < len(rows):
        result["next_offset"] = end
    return result


def plan_rows(engine, session, now, start, end, query):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    lower = engine.time(start) if start else today if not end else None
    upper = engine.time(end) if end else lower + timedelta(days=7)
    if end and len(end) == 10:
        upper += timedelta(days=1)
    if lower and upper <= lower:
        raise ValueError("结束时间须晚于开始时间")
    rows = [r for r in engine.plans(session) if (not lower or engine.time(r["end"]) > lower)
            and engine.time(r["start"]) < upper and query in (r["title"] + " " + r["location"])]
    if not start and not end:
        rows.sort(key=lambda r: (r["status"] in {"completed", "cancelled"}, engine.time(r["start"])))
    return rows


def overview(engine, session, now, user):
    data = engine.snapshot(session, now, user)
    if data["current"]:
        data["current"] = fields(data["current"], (*PLAN, "summary"))
    data["state"] = fields(data["state"], ("location", "energy", "hunger", "stress", "mood", "sleep_debt"))
    data["plans"] = [fields(r, PLAN, 50) for r in data["plans"][:3]]
    data["experiences"] = [fields(r, EVENT, 60) for r in data["experiences"] if not r["details"].get("共同经历")][:2]
    data["goals"] = [fields(r, GOAL, 50) for r in data["goals"][:2]]
    if "relationship" in data:
        data["relationship"] = fields(data["relationship"], RELATION)
    return data


async def query_life(plugin, session, user, topic, query, start, end, record_id, offset):
    engine, now = plugin.engine, plugin.now()
    if offset < 0:
        raise ValueError("offset 须为非负整数")
    if record_id:
        category = {"plans": "plan", "experiences": "experience", "goals": "goal"}.get(topic)
        if not category:
            raise ValueError("仅日程、经历和目标支持按编号查询")
        record = engine.owned(category, record_id, session)
        if category == "plan":
            record = public_plan(record)
        if category == "experience" and record["details"].get("共同经历"):
            raise ValueError("共同经历由原聊天按话题回忆")
        return compact(record, 500, 6)
    if topic == "life":
        return overview(engine, session, now, user)
    if topic == "plans":
        rows = plan_rows(engine, session, now, start, end, query)
        result = page(rows, PLAN, 10, offset)
        if not query and all(r["status"] == "cancelled" for r in rows):
            return {"查询结论": "所查时段没有有效日程。只按本次查询回答，勿把旧对话里的计划补进来。",
                    **(result if isinstance(result, dict) else {"items": result, "total": len(rows)})}
        if rows and isinstance(result, dict):
            times = [engine.time(row["start"]) for row in rows]
            return {"total": len(rows), "最早开始": min(times).isoformat(), "最晚开始": max(times).isoformat(),
                    "排序": "开始时间升序" if start or end else "未结束日程优先，分组内按开始时间升序", **result}
        return result
    if topic == "experiences":
        rows = engine.experiences(session, query, limit=None, include_moments=False)
        return page(rows, EVENT, 5, offset)
    if topic == "goals":
        rows = [g for g in plugin.store.all("goal") if engine.visible(g, session)
                and g["status"] == "active" and query in g["title"]]
        return page(rows, GOAL, 5, offset)
    if topic == "relationship":
        relation = engine.relationship(session, user)
        return {**fields(relation, RELATION), "近期变化": [fields(r, ("at", "reason", *RELATION))
                                                        for r in relation["history"][-3:]]}
    if topic == "memory":
        result = await plugin.memory.query(query, session)
        if result.get("hits"):
            return {"hits": [fields(hit, ("claim_id", "source", "type", "content"), 300) for hit in result["hits"][:5]]}
        return result
    raise ValueError("未知查询类型")
