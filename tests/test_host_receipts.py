"""宿主查询失败、平台送达与后续处理相互独立。"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_plugin import plugin


async def test_failed_history_keeps_chat_pending(plugin):
    from datetime import timedelta
    p = plugin
    now = p.now()
    p.chat_schedule.mark("private", now - timedelta(seconds=10), user_id="u")
    p.ctx.db.get.return_value = {"success": False, "error": "暂不可用"}
    await p.chat_schedule.process(now)
    assert p.store.get("runtime", "chat_schedule:private")["pending"]
    p.ctx.db.get.return_value = []
    await p.chat_schedule.process(now + timedelta(seconds=10))
    assert not p.store.get("runtime", "chat_schedule:private").get("pending")


async def test_confirmed_segments_survive_history_failure(plugin, caplog):
    p = plugin
    now = p.now()
    receipts = p.living.receipts
    receipts.accept("task", {"session": "a"}, now)
    receipts.turn["a"] = "task"
    receipts.observe("a", [{"item_type": "FunctionCallItem", "tool_call": {"call_id": "r", "func_name": "reply"}}])
    part = {"success": True, "segment": "下班啦", "message_id": "one", "post_delivery_errors": ["storage"]}
    p.ctx.db.get.side_effect = [
        {"tool_name": "reply", "timestamp": now.isoformat(),
         "tool_data": json.dumps({"success": True, "metadata": {"send_results": [part]}})},
        {"success": False, "error": "暂不可用"}]
    await receipts.refresh(now)
    await receipts.refresh(now)
    row = p.store.get("share_receipt", "task")
    assert row["sent_text"] == "下班啦" and receipts.sent_times("a", now.tzinfo) == [now]
    assert "storage" in caplog.text
    p.ctx.send.text.assert_not_awaited()


async def test_direct_delivery_warning_is_not_failure(plugin, caplog):
    p = plugin
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "下班啦"}))
    p.ctx.send.text.return_value = {"sent": True, "message_id": "one", "post_delivery_errors": ["hook"]}
    await p.living.receipts.express("a", "下班", {"session": "a", "record_id": "work", "topic": "下班"}, p.now())
    assert p.store.all("share_receipt")[0]["outcome"] == "实际已发送"
    assert "hook" in caplog.text
    p.ctx.send.text.assert_awaited_once()


async def test_wallet_check_retries_only_the_query(plugin):
    p = plugin
    now = p.now()
    with p.store.db:
        p.store.put("share_receipt", {"id": "bill", "session": "a", "outcome": "待核对",
            "history_after": 12, "topic": "这笔钱还清了"})
    p.ctx.db.get.side_effect = [TimeoutError(), {"success": False, "error": "读取失败"},
        [{"id": 13, "message_id": "one", "timestamp": now.isoformat(), "user_id": "bot", "account_id": "bot"}]]
    for _ in range(2):
        await p.living.receipts.refresh(now)
        assert p.store.get("share_receipt", "bill")["outcome"] == "待核对"
    await p.living.receipts.refresh(now)
    await p.living.receipts.refresh(now)
    assert p.store.get("share_receipt", "bill")["message_id"] == "one"
    p.ctx.send.text.assert_not_awaited()
