"""分享新意判断、发送原文与聊天预算的联动。"""
import json
import asyncio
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


@pytest.mark.parametrize("expectation,reply,gain", [("想听回应", "安慰", 2), ("想被安慰", "安慰", 3)])
@pytest.mark.parametrize("busy", [False, True])
async def test_return_after_disappointment(plugin, expectation, reply, gain, busy):
    receipts, now = plugin.living.receipts, plugin.now()
    with plugin.store.db:
        plugin.store.put("share_receipt", {"id": "ticket", "session": "a", "topic": "票根",
                         "sent_at": now.isoformat(), "expectation": expectation})
    for minute in range(10, 61, 10):
        receipts.waiting_mood("a", now + timedelta(minutes=minute))
    sequence = (["在忙"] if busy else []) + [reply, reply]
    for i, reaction in enumerate(sequence, 1):
        at = now + timedelta(hours=1, minutes=i)
        msg = receipts.receive("a", "user", reaction, at)
        receipts.respond("ticket", "a", "user", reaction, "answered", at, reaction, msg)
    changes = plugin.store.all("emotion")
    assert sum(r["mood"] for r in changes) == gain
    comfort = expectation == "想被安慰"
    assert sum(r["stress"] for r in changes) == (-1 if comfort else 0)
    history = plugin.engine.relationship("a", "user")["history"]
    assert len(history) == int(busy or comfort)
    assert plugin.engine.relationship("a", "other")["history"] == []
    assert plugin.store.get("share_receipt", "ticket")["reactions"][-1] == ("安慰" if comfort else "接上话")


async def test_comfort_eases_only_the_shared_activity_once(plugin):
    now = plugin.now()
    engine = plugin.engine
    engine.affect(-4, 2, "调整版面", now, plan_id="layout")
    engine.affect(-4, 2, "调整版面", now, plan_id="poster")
    with plugin.store.db:
        for _ in range(2):
            engine.ease_plan_effects("layout", now)
    actual = {e["plan_id"]: (e["mood"], e["stress"]) for e in plugin.store.all("effect")}
    assert actual == {"layout": (-2, 1), "poster": (-4, 2)}


async def test_private_diary_uses_day_of_feeling_and_public_draft_excludes_it(plugin):
    now = plugin.now().replace(hour=12)
    yesterday = now - timedelta(days=1)
    with plugin.store.db:
        plugin.store.put("share_receipt", {"id": "private-note", "session": "a", "topic": "悄悄说的心事",
                         "expectation": "想被安慰", "sent_at": yesterday.isoformat(), "mood_history": [
                             {"at": yesterday.isoformat(), "feeling": "有点落空"},
                             {"at": (now - timedelta(seconds=1)).isoformat(), "feeling": "松了口气"}]})
    feelings = plugin.diary.material(now.date(), now)["私聊分享心情"]
    assert [r["心情"] for r in feelings] == ["松了口气"]
    with plugin.store.db:
        plugin.store.put("diary", {"id": now.date().isoformat(), "status": "已生成", "material": {"私聊分享心情": feelings}})
    with pytest.raises(ValueError, match="空间随笔"):
        await plugin.diary_publisher.prepare(now.date().isoformat(), now)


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
    assert "本次经历发生时间=" in prompt and "当前时间=" in prompt and "约1小时前" in prompt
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
    assert [r["mood"] for r in plugin.store.all("emotion")] == [-2, 2, 2, 1]
    assert plugin.store.all("emotion")[-1]["stress"] == -1
    assert len(plugin.store.all("share_receipt")) == 1
    plugin.ctx.send.text.assert_not_called()


async def test_reply_before_host_tool_record_arrives(plugin):
    r, now = plugin.living.receipts, plugin.now()
    row = {"session": "a", "topic": "灯笼", "expectation": "想听回应"}
    r.accept("task", row, now)
    with plugin.store.db:
        plugin.store.put("share_receipt", {**plugin.store.get("share_receipt", "task"), "calls": {"call": "reply"}})
    plugin.ctx.db.get.return_value = None
    await r.receive_private("a", "user", "  灯笼真好看\n", now + timedelta(seconds=3), True)
    async def get(table, **kwargs):
        if table == "ToolRecord":
            return {"timestamp": now.isoformat(), "tool_name": "reply", "tool_data": json.dumps(
                {"success": True, "metadata": {"sent_message_ids": ["msg"]}})}
        return {"timestamp": now.isoformat(), "processed_plain_text": "灯笼做好了"}
    plugin.ctx.db.get.side_effect = get
    plugin.ctx.llm.generate.return_value = {"success": True, "response": '{"receipt_id":"task","reaction":"接上话"}'}
    await r.refresh(now + timedelta(minutes=10))
    await r.refresh(now + timedelta(minutes=20))
    row = plugin.store.get("share_receipt", "task")
    assert row["response_text"] == "灯笼真好看" and row["observed_at"] and row["reactions"] == ["接上话"]
    assert "early_replies" not in row
    await r.notice_reaction("a", "user", "下雨了", now + timedelta(minutes=21), plugin.config)
    assert plugin.ctx.llm.generate.await_count == 1


async def test_comfort_in_flight_survives_next_message_and_new_notices(plugin):
    r, now = plugin.living.receipts, plugin.now()
    with plugin.store.db:
        for i in range(5):
            row = {"id": str(i), "session": "a", "sent_at": (now + timedelta(seconds=i)).isoformat(), "topic": "琴谱被退回"}
            plugin.store.put("share_receipt", {**row, **({"expectation": "想被安慰"} if i == 0 else {"notice": True})})
    for i in range(1, 8):
        r.waiting_mood("a", now + timedelta(minutes=i * 10))
    assert [e["mood"] for e in plugin.store.all("emotion")] == [-2]
    started, finish = asyncio.Event(), asyncio.Event()
    async def classify(prompt, **kwargs):
        assert "琴谱被退回" in prompt
        started.set()
        await finish.wait()
        return {"success": True, "response": '{"receipt_id":"0","reaction":"安慰"}'}
    plugin.ctx.llm.generate.side_effect = classify
    at = now + timedelta(minutes=71)
    first = r.receive("a", "u", "\n 抱抱你  ", at)
    task = asyncio.create_task(r.notice_reaction("a", "u", "抱抱你", at, plugin.config, first))
    await started.wait()
    later = r.receive("a", "u", "我去开会", at + timedelta(seconds=1))
    finish.set()
    await task
    r.respond("0", "a", "u", "去开会", "answered", at, "在忙", later)
    assert plugin.store.get("share_receipt", "0")["reactions"] == ["安慰"]
    assert "安慰" in plugin.store.get("share_receipt", "0")["feeling"]
    assert "handled_receipt" not in later
    assert [(e["mood"], e["stress"]) for e in plugin.store.all("emotion")] == [(-2, 0), (5, -1)]
    with plugin.store.db:
        plugin.store.put("share_receipt", {"id": "casual", "session": "a", "sent_at": now.isoformat(), "topic": "饭", "expectation": "随手分享"})
    r.respond("casual", "a", "u", "聊吃饭", "answered", at, "安慰", later)
    assert plugin.store.count("emotion") == 2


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
