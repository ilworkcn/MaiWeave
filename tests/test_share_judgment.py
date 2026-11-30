"""分享新意判断、发送原文与聊天预算的联动。"""
import json
from datetime import timedelta
from unittest.mock import AsyncMock
import pytest
from test_plugin import plugin
from test_proactive_modes import prepare
from maiweave.integrations.share_receipts import planner_task


def test_own_split_message_after_share_task_preserves_receipt():
    task = "proactive:ilworkcn.maiweave:1234"
    def item(text):
        return {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": text}]}
    items = [item(f'<plugin_proactive_task id="{task}" plugin_id="ilworkcn.maiweave">'),
             item('<message user="麦麦" is_self_message="true">上一句的第二段</message>')]
    assert planner_task(items) == task
    assert planner_task(items + [item('<message user="读者">我回来了</message>')]) == ""


@pytest.mark.parametrize("mode", ["主动表达", "自然交流"])
async def test_similar_meal_waits_and_new_progress_sends(plugin, monkeypatch, mode):
    now=prepare(plugin,monkeypatch)
    plugin.config.proactive.mode=mode
    with plugin.store.db:
        plugin.store.put("share_receipt",{"id":"earlier","session":"chat-a","sent_at":(now-timedelta(hours=2)).isoformat(),"created":(now-timedelta(hours=2)).isoformat(),"outcome":"实际已发送","topic":"煮面","sent_text":"煮了一碗面，吃完了。"})
        for row in plugin.store.all("experience"):
            row.update(summary="又煮了一碗面",occurred_at=(now-timedelta(hours=1)).isoformat(),importance=8)
            plugin.store.put("experience",row)
    plugin.ctx.llm.generate.side_effect=None
    plugin.ctx.llm.generate.return_value={"success":True,"response":json.dumps({"send":False,"reason":"刚分享过煮面，暂时没有新进展"})}
    await plugin.living.share(now)
    plugin.ctx.send.text.assert_not_awaited()
    plugin.ctx.maisaka.proactive.trigger.assert_not_awaited()
    row=plugin.store.all("share_receipt")[-1]
    assert row["outcome"]=="稍后再聊" and not row.get("sent_at")
    assert not plugin.living.share_ready(row["record_id"],"chat-a",now+timedelta(minutes=1))
    prompt=plugin.ctx.llm.generate.await_args.args[0]
    assert "煮了一碗面，吃完了" in prompt
    assert "本次经历发生时间=" in prompt and "当前时间=" in prompt
    assert "刚发生" not in prompt
    plugin.ctx.llm.generate.return_value={"success":True,"response":json.dumps({"send":True,"reason":"这次做法有具体新发现"})}
    await plugin.living.share(now+timedelta(minutes=plugin.config.proactive.retry_minutes))
    if mode=="主动表达":
        plugin.ctx.send.text.assert_awaited_once()
        assert plugin.store.all("share_receipt")[-1]["sent_text"]==plugin.ctx.maisaka.reply.generate.return_value["text"]
    else:
        plugin.ctx.maisaka.proactive.trigger.assert_awaited_once()
    assert all(r["feature"]=="分享判断" for r in plugin.store.all("model_usage"))


@pytest.mark.parametrize("budget",[1200,2400,4800])
@pytest.mark.parametrize("kind",["group","private"])
async def test_sent_text_respects_chat_budget(plugin,budget,kind):
    now=plugin.now()
    plugin.chat_context.kinds[kind]=kind
    setattr(plugin.config.context,kind+"_chars",budget)
    with plugin.store.db:
        for i in range(3):
            plugin.store.put("share_receipt",{"id":str(i),"session":kind,"sent_at":now.isoformat(),"topic":"煮面","sent_text":"今天的面条很好吃。"*60})
    text=plugin.context_text(kind,text="你刚才说的面条")
    assert len(text)<=budget
    assert len(plugin.living.receipts.context(kind,now))==3


@pytest.mark.parametrize("quoted", [False, True])
async def test_planner_receipt_collects_sent_segments(plugin, quoted):
    now=plugin.now()
    with plugin.store.db:
        plugin.store.put("share_receipt",{"id":"task","session":"chat-a","created":now.isoformat(),"outcome":"MaiBot 已受理","calls":{"call":"reply"}})
    async def get(table,**kwargs):
        if table=="ToolRecord":
            meta = {"sent_message_ids":["one","two"]}
            if quoted:
                meta["send_results"] = [{"success": True, "message_id": "one", "segment": "傍晚煮了面。", "set_quote": True},
                                        {"success": True, "message_id": "two", "segment": "这次加了蘑菇。"}]
            return {"tool_name":"reply","timestamp":now.isoformat(),"tool_data":json.dumps({"success":True,"metadata":meta})}
        return {"timestamp":now.isoformat(),"processed_plain_text":{"one":("晚饭吃什么？ " if quoted else "")+"傍晚煮了面。","two":"这次加了蘑菇。"}[kwargs["filters"]["message_id"]]}
    plugin.ctx.db.get.side_effect=get
    await plugin.living.receipts.refresh(now)
    row=plugin.store.get("share_receipt","task")
    assert row["sent_text"]=="傍晚煮了面。\n这次加了蘑菇。"
    assert row["outcome"]=="实际已发送"


async def test_latest_share_is_ordered_by_instant_across_offsets(plugin):
    from datetime import datetime
    now = datetime.fromisoformat("2026-06-02T10:00:00+08:00")
    with plugin.store.db:
        for key, stamp in [("first", "2026-06-02T08:00:00+08:00"), ("last", "2026-06-02T01:00:00+00:00")]:
            plugin.store.put("share_receipt", {"id":key, "session":"a", "sent_at":stamp, "created":stamp})
    plugin.living.receipts.receive("a", "user", "收到", now)
    assert "observed_at" in plugin.store.get("share_receipt", "last")
    assert plugin.living.receipts.history([], now.tzinfo)[0]["id"] == "last"


async def test_private_share_mood_survives_midnight_and_counts_each_reaction_once(plugin):
    start = plugin.now().replace(hour=23, minute=25)
    receipts = plugin.living.receipts
    with plugin.store.db:
        plugin.store.put("share_receipt", {"id": "scarf", "session": "private", "sent_at": start.isoformat(),
                         "topic": "围巾拆线了", "expectation": "想被安慰"})
    for minute in range(10, 91, 10):
        now = start + timedelta(minutes=minute)
        receipts.waiting_mood("private", now)
        receipts.waiting_mood("private", now)
    assert [r["mood"] for r in plugin.store.all("emotion")] == [-2]
    for text, reaction in [("我开完会再聊围巾", "在忙"), ("后来怎么办了", "接上话"), ("抱抱，辛苦啦", "安慰")]:
        now += timedelta(minutes=1)
        receipts.receive("private", "user", text, now)
        plugin.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"receipt_id": "scarf", "reaction": reaction})}
        await receipts.notice_reaction("private", "user", text, now, plugin.config)
        receipts.respond("scarf", "private", "user", text, "answered", now, reaction)
        receipts.waiting_mood("private", now)
    assert [r["mood"] for r in plugin.store.all("emotion")] == [-2, 2, 2, 3]
    assert len(plugin.store.all("share_receipt")) == 1
    plugin.ctx.send.text.assert_not_called()


async def test_casual_and_other_private_stream_leave_mood_alone(plugin):
    now = plugin.now()
    with plugin.store.db:
        for session, expectation in [("a", "随手分享"), ("b", "想被安慰")]:
            plugin.store.put("share_receipt", {"id": session, "session": session, "topic": "猫",
                             "sent_at": now.isoformat(), "expectation": expectation})
    receipts = plugin.living.receipts
    receipts.receive("a", "a", "我刚回来", now)
    await receipts.notice_reaction("a", "a", "我刚回来", now, plugin.config)
    receipts.waiting_mood("b", now + timedelta(hours=8))
    assert not plugin.store.all("emotion")
    plugin.ctx.llm.generate.assert_not_called()

    receipts.receive("b", "b", "这样呀", now)
    await receipts.notice_reaction("b", "b", "这样呀", now, plugin.config)
    plugin.ctx.llm.generate.assert_not_called()
    receipts.receive("b", "b", "我今天心里难受，你能陪我一下吗？", now)
    plugin.ctx.llm.generate.return_value = {"success": True, "response": '{"reaction":"无关"}'}
    await receipts.notice_reaction("b", "b", "我今天心里难受，你能陪我一下吗？", now, plugin.config)
    assert not plugin.store.all("emotion")
