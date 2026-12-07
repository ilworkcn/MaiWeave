from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest

from maiweave.core.models import PlanInput
from test_plugin import plugin


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_scheduled_tool_during_sleep(plugin, mode):
    p = plugin
    now = p.now().replace(hour=23, minute=15, second=0, microsecond=0)
    p.now = lambda: now
    earlier = now - timedelta(minutes=30)
    session = "测试私聊"
    cfg = p.config.proactive
    cfg.session_ids, cfg.enabled, cfg.mode = [session], True, mode
    p.engine.create_plan(PlanInput(title="睡觉", kind="sleep", start=earlier.isoformat(),
        end=(now + timedelta(hours=7)).isoformat()), "", earlier)
    plan = p.spatial.schedule(PlanInput(title="用MCP查健康并催睡", participants=["听众"],
        start=now.isoformat(), end=(now + timedelta(minutes=15)).isoformat()), session, earlier)
    service = p.scheduled_tools
    cfg.daily_limit = 0
    await service.tick(now)
    cfg.daily_limit = 1
    await service.tick(now - timedelta(seconds=1))
    p.ctx.maisaka.proactive.trigger.assert_not_awaited()
    await service.tick(now)
    row, = p.store.all("share_receipt")
    p.living.receipts.turn[session] = row["id"]
    p.living.receipts.observe(session, [{"item_type": "FunctionCallItem",
        "tool_call": {"call_id": "健康查询", "func_name": "read_health_status"}}])
    p.ctx.db.get.return_value = {"tool_name": "read_health_status",
        "tool_data": json.dumps({"provider_type": "mcp", "success": True, "content": "今天步行 3210 步"})}
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "今天走了3210步，去睡吧。"}))
    async def send(text, target, **kwargs):
        assert p.living.quiet_sleep(now, session)
        assert (await p.sleep_before_send({"session_id": target, "processed_plain_text": text}))["action"] == "continue"
        assert (await p.sleep_before_send({"session_id": target, "processed_plain_text": "另一条聊天"}))["action"] == "abort"
        return {"sent": True, "message_id": "测试回执"}
    p.ctx.send.text.side_effect = send
    await service.tick(now)
    await service.tick(now + timedelta(minutes=16))
    assert p.store.get("plan", plan["id"])["status"] == "completed"
    assert p.store.get("share_receipt", row["id"])["tool_success"]
    p.ctx.maisaka.proactive.trigger.assert_awaited_once()
    p.ctx.send.text.assert_awaited_once()


async def test_paused_tool_occurrence_expires_without_confirmation(plugin):
    now = plugin.now()
    plan = plugin.engine.create_plan(PlanInput(title="用 MCP 查健康", participants=["听众"],
        start=now.isoformat(), end=(now + timedelta(minutes=15)).isoformat()), "测试私聊", now)
    plugin.config.proactive.daily_limit = 0
    plugin.engine.advance(now + timedelta(minutes=16))
    row = plugin.store.get("plan", plan["id"])
    assert row["status"] == "blocked"
    assert "未执行" in row["blocking_reason"]


def tool_at(p, now, title="用 MCP 查健康"):
    p.config.proactive.enabled = True
    p.config.proactive.session_ids = ["a"]
    return p.engine.create_plan(PlanInput(title=title, participants=["同伴"], start=now.isoformat(),
        end=(now + timedelta(minutes=15)).isoformat()), "a", now)


@pytest.mark.parametrize("content", ["", None, "  ", "走了三千步"])
@pytest.mark.parametrize("delivered", [True, False])
async def test_stop_waits_for_result_and_only_retries_delivery(plugin, content, delivered):
    p = plugin
    now = p.now()
    plan = tool_at(p, now)
    await p.scheduled_tools.tick(now)
    row, = p.store.all("share_receipt")
    row["calls"] = {"read": "read_health", "done": "stop"}
    p.store.put("share_receipt", row)
    p.ctx.db.get.side_effect = [None, {"tool_name":"read_health", "tool_data":json.dumps(
        {"success":True, "provider_type":"mcp", "content":content})}]
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success":True,"text":"走了三千步"}))
    p.ctx.send.text.side_effect = [{"sent":False}, {"sent":delivered,"message_id":"success"}]
    await p.scheduled_tools.tick(now)
    p.ctx.send.text.assert_not_awaited()
    await p.scheduled_tools.tick(now + timedelta(minutes=1))
    assert p.store.get("plan", plan["id"])["status"] != "completed"
    await p.scheduled_tools.tick(now + timedelta(minutes=2))
    await p.scheduled_tools.tick(now + timedelta(minutes=3))
    assert p.ctx.send.text.await_count == 2
    assert p.ctx.send.text.await_args_list[0] == p.ctx.send.text.await_args_list[1]
    ok = bool(content and content.strip())
    assert p.store.get("plan", plan["id"])["status"] == ("completed" if ok and delivered else "blocked")
    p.ctx.maisaka.reply.generate.assert_awaited_once()
    prompt = p.ctx.maisaka.reply.generate.await_args.args[1]
    assert ("走了三千步" in prompt) == ok
    assert "工具返回了空结果" not in prompt
    assert p.ctx.db.get.await_count == 2
    p.ctx.maisaka.proactive.trigger.assert_awaited_once()


async def test_one_failed_trigger_keeps_other_tasks_running(plugin):
    now = plugin.now()
    tool_at(plugin, now)
    tool_at(plugin, now, "用 MCP 查天气")
    plugin.ctx.maisaka.proactive.trigger.side_effect = [RuntimeError("本次未受理"), {"success":True,"task_id":"next"}]
    await plugin.scheduled_tools.tick(now)
    assert plugin.store.get("share_receipt","next")["outcome"] == "MaiBot 已受理"


async def test_same_chat_waits_for_planner_and_recovers_local_id(plugin):
    p = plugin
    now = p.now()
    first = tool_at(p, now)
    tool_at(p, now + timedelta(seconds=1), "用 MCP 查天气")
    p.ctx.maisaka.proactive.trigger.side_effect = [{"success": True, "task_id": key} for key in ("one", "two")]
    await p.scheduled_tools.tick(now + timedelta(seconds=2))
    row = p.store.get("share_receipt", "one")
    row["calls"] = {"search": "tool_search", "read": "read_health"}
    p.store.put("share_receipt", row)
    await p.scheduled_tools.tick(now + timedelta(seconds=4))
    p.ctx.send.text.assert_not_awaited()
    row["calls"]["done"] = "stop"
    p.store.put("share_receipt", row)
    p.ctx.db.get.return_value = {"tool_name": "read_health", "tool_data": json.dumps(
        {"success": True, "provider_type": "mcp", "content": "走了三千步"})}
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "走了三千步"}))
    p.ctx.send.text.return_value = {"sent": True, "message_id": None}
    p.ctx.message = SimpleNamespace(get_by_time_in_chat=AsyncMock(return_value=[{
        "platform": "internal", "account_id": "bot", "message_info": {"user_info": {"user_id": "bot"}},
        "processed_plain_text": "走了三千步", "message_id": "local-result"}]))
    await p.scheduled_tools.tick(now + timedelta(seconds=6))
    assert p.store.get("plan", first["id"])["status"] == "completed"
    assert p.store.get("share_receipt", "one")["message_id"] == "local-result"
    p.ctx.maisaka.proactive.trigger.assert_awaited_once()
    await p.scheduled_tools.tick(now + timedelta(seconds=8))
    assert p.store.get("share_receipt", "two")["outcome"] == "MaiBot 已受理"


async def test_expired_task_does_not_delay_next_task(plugin):
    now = plugin.now()
    old = tool_at(plugin, now - timedelta(minutes=20))
    current = tool_at(plugin, now)
    await plugin.scheduled_tools.tick(now)
    assert plugin.store.get("plan", old["id"])["status"] == "blocked"
    assert plugin.store.get("plan", current["id"])["tool_task"]
    plugin.ctx.maisaka.proactive.trigger.assert_awaited_once()


@pytest.mark.parametrize("success", [True, False])
async def test_raw_tool_error_and_payload_stay_out_of_chat(plugin, success):
    p, now = plugin, plugin.now()
    plan = tool_at(p, now)
    await p.scheduled_tools.tick(now)
    row, = p.store.all("share_receipt")
    row["calls"] = {"one":"read_health", "done":"stop"}
    p.store.put("share_receipt", row)
    p.ctx.db.get.return_value = {"tool_name":"read_health", "tool_data":json.dumps({
        "success":success, "provider_type":"mcp", "content":{"raw":"内部结构"}, "error_message":"HTTP 500 Internal Error"})}
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success":False}))
    p.ctx.send.text.return_value = {"sent":True,"message_id":"sent"}
    await p.scheduled_tools.tick(now)
    text = p.ctx.send.text.await_args.args[0]
    assert all(word not in text for word in ("HTTP", "MCP", "内部结构", "工具"))
    assert p.store.get("plan", plan["id"])["status"] == "blocked"
    p.ctx.maisaka.proactive.trigger.assert_awaited_once()


@pytest.mark.parametrize("reply", ["等我弄明白了再跟你说。", "我晚点再传一次。", "我知道了，先这样。"])
async def test_failed_task_does_not_promise_a_retry(plugin, reply):
    p, now = plugin, plugin.now()
    tool_at(p, now)
    await p.scheduled_tools.tick(now)
    row, = p.store.all("share_receipt")
    p.store.put("share_receipt", {**row, "calls": {"done": "stop"}})
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={
        "success": True, "text": reply}))
    p.ctx.send.text.return_value = {"sent": True, "message_id": "sent"}
    await p.scheduled_tools.tick(now)
    assert "没拿到结果" in p.ctx.send.text.await_args.args[0]
