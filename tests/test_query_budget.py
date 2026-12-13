"""Planner 工具只带出必要的业务结果。"""

import json
from datetime import timedelta
from unittest.mock import AsyncMock

from test_plugin import plugin
from maiweave.core.models import PlanInput


def checked(result):
    assert len(json.dumps(result, ensure_ascii=False)) <= 3000
    assert result["success"], result
    return result["content"]


async def test_query_plan_range_and_pages(plugin):
    p = plugin
    today = p.now().replace(hour=0, minute=0, second=0, microsecond=0)
    past = today - timedelta(days=3)
    sample = p.engine.create_plan(PlanInput(title="整理书架", start=(today+timedelta(days=1)).isoformat(),
        end=(today+timedelta(days=1, hours=1)).isoformat(), location="住处"), "a", p.now())
    with p.store.db:
        for i in range(2000):
            t = past - timedelta(minutes=30*i)
            p.store.put("plan", {**sample, "id": str(i), "status": "completed", "start": t.isoformat(),
                "end": (t+timedelta(minutes=30)).isoformat(), "changes": [{"reason": "旧修改"*40}]})
        p.store.put("plan", {**sample, "id": "other", "session_id": "b",
            "start": (today+timedelta(days=2)).isoformat(), "end": (today+timedelta(days=2,hours=1)).isoformat()})
        p.store.put("plan", {**sample, "id": "later", "start": (today+timedelta(days=7)).isoformat(),
                             "end": (today+timedelta(days=8)).isoformat()})
    async def plans(**kw):
        return checked(await p.query("plans", stream_id="a", **kw))
    default = await plans()
    assert [r["id"] for r in default] == [sample["id"]]
    args = dict(start=(past-timedelta(days=60)).isoformat(), end=today.isoformat())
    first = await plans(**args)
    assert first["total"] == 2000 and 0 < len(first["items"]) <= 10
    assert first["remaining"] == 2000 - first["next_offset"]
    assert first["最早开始"] == (past - timedelta(minutes=30*1999)).isoformat()
    assert first["最晚开始"] == past.isoformat()
    assert first["排序"] == "开始时间升序"
    second = await plans(**args, offset=first["next_offset"])
    assert not {r["id"] for r in first["items"]} & {r["id"] for r in second["items"]}
    day = str(past.date())
    assert [r["id"] for r in await plans(start=day, end=day)] == ["0"]
    assert not await plans(query="电影院")
    assert not (await p.query("plans", record_id="other", stream_id="a"))["success"]
    assert "changes" not in await plans(record_id="0")
    assert p.store.get("plan", "0")["changes"]
    saved = checked(await p.change_plan(default[0]["id"], "update", {"title": "整理旧书"}, stream_id="a"))
    assert (await plans(record_id=saved["id"]))["title"] == "整理旧书"
    assert checked(await p.change_plan(saved["id"], "cancel", stream_id="a"))["status"] == "cancelled"
    cancelled = await plans()
    assert "没有有效日程" in cancelled["查询结论"] and cancelled["items"][0]["status"] == "cancelled"
    empty = await plans(start=str(today.date()), end=str(today.date()))
    assert empty["total"] == 0 and "没有有效日程" in empty["查询结论"]


async def test_query_limits_other_topics(plugin):
    p = plugin
    long = "内容"*3000
    now = p.now().isoformat()
    with p.store.db:
        for i in range(30):
            p.store.put("experience", dict(id=str(i), session_id="a", summary="旧书"+long, source="reported",
                details={"过程": long}, history=[long], occurred_at=now))
            p.store.put("goal", dict(id=str(i), session_id="a", status="active", title="阅读", reason=long))
        p.store.put("goal", dict(id="done", session_id="a", status="completed", title="已完成"))
        p.store.put("experience", dict(id="shared", session_id="a", summary="只有我们知道", source="observed",
            details={"共同经历": "other"}, occurred_at=now))
        p.store.put("relationship", {**p.engine.relationship("a", "user"), "history": [{"reason":long}]*80})
    async def query(topic, **kw):
        return checked(await p.query(topic, stream_id="a", user_id="user", **kw))
    assert len((await query("experiences", query="旧书"))["items"]) == 5
    assert "history" not in await query("experiences", record_id="0")
    assert not (await p.query("experiences", record_id="shared", stream_id="a"))["success"]
    assert (await query("goals"))["total"] == 30
    assert (await query("goals", record_id="done"))["status"] == "completed"
    assert "只有我们知道" not in str(await query("life"))
    assert len((await query("relationship"))["近期变化"]) == 3
    p.memory.query = AsyncMock(return_value={"summary":long, "hits":[{"content":long,"metadata":long}]*5})
    result = await query("memory", query="诗集")
    assert "summary" not in result and result["hits"][0]["content"].startswith("内容")
    p.memory.query.assert_awaited_once_with("诗集", "a")


async def test_large_tool_receipts_keep_action_and_data(plugin):
    p = plugin
    now = p.now()
    start = now+timedelta(days=1)
    plan = p.engine.create_plan(PlanInput(title="看书", start=start.isoformat(),
        end=(start+timedelta(hours=1)).isoformat(), location="住处"), "a", now)
    with p.store.db:
        p.store.put("plan", {**plan, "changes": [{"reason":"旧修改"*30}]*100})
        for i in range(70):
            p.store.put("routine", {"id":str(i), "session_id":"a", "title":"散步"*25})
    result = checked(await p.change_plan(plan["id"], "cancel", stream_id="a"))
    assert result["id"] == plan["id"] and result["model_error_receipt"] == "已取消「看书」。"
    assert len(p.store.get("plan", plan["id"])["changes"]) >= 100
    rows = await p.routine_tool("list", stream_id="a")
    assert len(json.dumps(rows, ensure_ascii=False)) <= 3000
    assert rows["remaining"] + len(rows["items"]) == 70
