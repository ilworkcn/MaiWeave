"""私聊闲问与等待只按本聊天实际送达和回应判断。"""
from datetime import timedelta

import pytest
from test_plugin import plugin
from test_proactive_modes import prepare
from test_web_research import prepare as web, plan


def private(p, monkeypatch):
    now = prepare(p, monkeypatch)
    p.config.memory.enabled = False
    p.ctx.chat.get_all_streams.return_value = [{"stream_id": "chat-a", "platform": "qq", "user_id": "alice"}]
    p.ctx.llm.generate.return_value = {"success": True, "response": '{"send":true,"reason":"想知道近况"}'}
    p.chat_schedule.mark("chat-a", now - timedelta(hours=3), "alice")
    with p.store.db:
        for row in p.store.all("experience"):
            p.store.delete("experience", row["id"])
        p.store.put("profile", dict(id="me", session_id="chat-a", person_id="qq:alice", user_id="alice",
                                    intimacy_mode="manual", intimacy=2, relationship="朋友"))
    return now


def sent(p, now, key, expectation="随手分享"):
    stamp = now.isoformat()
    with p.store.db:
        p.store.put("share_receipt", dict(id=key, session="chat-a", sent_at=stamp, created=stamp, record_id=key,
                    outcome="实际已发送", topic="小木扣", expectation=expectation, settled=True))


async def test_idle_once_and_last_bot_turn(plugin, monkeypatch):
    p = plugin
    now = private(p, monkeypatch)
    p.chat_schedule.mark("chat-a", now - timedelta(hours=2), bot_id="bot")
    await p.living.share(now)
    assert not p.ctx.llm.generate.called
    await p.living.share(now + timedelta(hours=1))
    assert p.store.all("share_receipt")[0]["personal"] == "问近况"
    p.living.receipts.receive("chat-a", "alice", "好呀", now + timedelta(hours=2))
    await p.living.share(now + timedelta(hours=6))
    assert p.ctx.send.text.await_count == 1


@pytest.mark.parametrize("status", ["忙碌", "外出", "免打扰", "准备睡觉"])
async def test_pause_before_judgment(plugin, monkeypatch, status):
    p = plugin
    now = private(p, monkeypatch)
    with p.store.db:
        p.store.put("person_state", dict(id="qq:alice", session_id="chat-a", status=status, activity={},
                    said_at=now.isoformat(), expires_at=(now + timedelta(hours=1)).isoformat()))
    await p.living.share(now)
    assert not p.ctx.llm.generate.called and not p.ctx.send.text.called


async def test_only_one_wait_then_return(plugin, monkeypatch):
    p = plugin
    now = private(p, monkeypatch)
    sent(p, now - timedelta(minutes=150), "a")
    sent(p, now - timedelta(minutes=80), "b")
    await p.living.share(now)
    p.living.settle_shares()
    assert len(p.store.all("effect")) == 1
    assert p.mood_reasons(now + timedelta(minutes=3))[0]["active"]
    await p.living.share(now + timedelta(hours=2))
    assert p.ctx.send.text.await_count == 1
    p.living.receipts.receive("chat-b", "bob", "在呢", now + timedelta(hours=2))
    assert p.store.get("sharing", "chat-a").get("waiting_for_reply")
    p.living.receipts.receive("chat-a", "alice", "在呢", now + timedelta(hours=2))
    assert not p.store.get("sharing", "chat-a").get("waiting_for_reply")
    assert p.store.all("effect")[0]["status"] == "resolved"


async def test_disappointed_waits_another_interval(plugin, monkeypatch):
    p = plugin
    now = private(p, monkeypatch)
    sent(p, now - timedelta(hours=2), "a", "想被安慰")
    for n in range(10, 61, 10):
        p.living.receipts.waiting_mood("chat-a", now - timedelta(minutes=120-n))
    assert not p.living.receipts.personal_turn("chat-a", now - timedelta(seconds=1), True)
    turn = p.living.receipts.personal_turn("chat-a", now, True)
    assert turn[0] == "有点想你" and "小木扣" in turn[2]
    assert len(p.mood_reasons(now)) == 1
    p.engine.affect(2, 0, "工作顺利", now)
    assert len(p.mood_reasons(now)) == 2


async def test_exhausted_research_still_reflects(plugin):
    p = plugin
    now = web(p)
    p.config.world.explore_daily_limit = 1
    with p.store.db:
        p.store.put("research_task", dict(id="used", autonomous=True, attempts=1, at=now.isoformat()))
    item = plan(p, now, True)
    at = now + timedelta(minutes=21)
    p.engine.advance(at)
    await p.world.process(at)
    assert not p.ctx.web.search.called
    assert (await p.world.exploration_status(at))["used"] == 1
    p.ctx.llm.generate.return_value = {"success": True, "response":
        '{"activity":"学习做饭","subject":"土豆饼","summary":"想了想做土豆饼的步骤","details":{"感想":"有点想动手试试"},'
        '"enjoyment":2,"importance":4,"score_reason":"感兴趣","completed":true}'}
    await p.continuity.process(at)
    assert "禁止编造" in p.ctx.llm.generate.call_args.args[0]
    assert p.store.get("plan", item["id"])["activity_label"] == "学习做饭"


@pytest.mark.parametrize("case", ["群聊", "普通关系", "零额度", "冷却", "前一条已回"])
async def test_no_nudge_outside_window(plugin, monkeypatch, case):
    p = plugin
    now = private(p, monkeypatch)
    sent(p, now - timedelta(minutes=155), "a")
    if case == "前一条已回":
        p.living.receipts.receive("chat-a", "alice", "好看", now - timedelta(minutes=125))
    sent(p, now - timedelta(minutes=10 if case == "冷却" else 80), "b")
    if case == "群聊":
        p.ctx.chat.get_all_streams.return_value[0]["group_id"] = "group"
    if case == "普通关系":
        with p.store.db:
            p.store.put("profile", {**p.store.get("profile", "me"), "intimacy": 1})
    if case == "零额度":
        p.config.proactive.daily_limit = 0
    await p.living.share(now)
    assert not p.ctx.llm.generate.called and not p.ctx.send.text.called


@pytest.mark.parametrize("waiting", [False, True])
async def test_natural_silence_doesnt_change_mood(plugin, monkeypatch, waiting):
    p = plugin
    now = private(p, monkeypatch)
    p.config.proactive.mode = "自然交流"
    task = "proactive:ilworkcn.maiweave:1234"
    p.ctx.maisaka.proactive.trigger.return_value = {"success": True, "task_id": task}
    if waiting:
        sent(p, now - timedelta(minutes=150), "a")
        sent(p, now - timedelta(minutes=80), "b")
    await p.living.share(now)
    p.ctx.llm.generate.assert_not_awaited()
    assert p.store.get("share_receipt", task)["personal"] == ("有点想你" if waiting else "问近况")
    trigger = {"item_type": "UserMessageItem", "parts": [{"type": "text", "text":
        f'<plugin_proactive_task id="{task}" plugin_id="ilworkcn.maiweave">'}]}
    tools = [{"function": {"name": name}} for name in ("reply", "stop", "wait", "schedule", "tool_search")]
    result = await p.planner_context(session_id="chat-a", items=[trigger], tool_definitions=tools)
    assert [t["function"]["name"] for t in result["modified_kwargs"]["tool_definitions"]] == ["reply", "stop", "wait"]
    result = await p.planner_receipt("chat-a", [{"item_type": "FunctionCallItem",
        "tool_call": {"func_name": name, "call_id": name, "args": {"seconds": 600}}}
        for name in (["schedule", "wait"] if waiting else ["schedule"])])
    calls = result["modified_kwargs"]["output_items"]
    assert len(calls) == 1 and calls[0]["tool_call"]["func_name"] == "wait" and not calls[0]["tool_call"]["args"]
    await p.living.share(now + timedelta(hours=2))
    assert p.ctx.maisaka.proactive.trigger.await_count == 1
    assert not p.store.all("effect")
    assert p.living.share_summary(now)[0]["sent"] == (2 if waiting else 0)


async def test_interrupted_generation(plugin, monkeypatch):
    p = plugin
    now = private(p, monkeypatch)
    async def incoming(*args, **kwargs):
        p.chat_schedule.mark("chat-a", now + timedelta(seconds=1), "alice")
        return {"success": True, "text": "今天还好吗？"}
    p.ctx.maisaka.reply.generate.side_effect = incoming
    await p.living.share(now)
    assert not p.ctx.send.text.called
    assert p.store.all("share_receipt")[0]["outcome"] == "稍后再聊"


async def test_failed_research_releases_activity(plugin):
    p = plugin
    now = web(p)
    item = plan(p, now, True)
    p.engine.advance(now + timedelta(seconds=1))
    p.ctx.web.search.side_effect = RuntimeError("服务繁忙")
    for n in [0, 5, 10]:
        with pytest.raises(RuntimeError):
            await p.world.process(now + timedelta(minutes=n))
    assert p.store.get("research_task", item["id"])["status"] == "无资料"
    assert (await p.world.exploration_status(now))["used"] == 1


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_free_state_allows_personal_turn(plugin, monkeypatch, mode):
    now = private(plugin, monkeypatch)
    plugin.config.proactive.mode = mode
    with plugin.store.db:
        plugin.store.put("person_state", dict(id="qq:alice", session_id="chat-a", status="空闲", activity={},
                         said_at=now.isoformat(), expires_at=(now + timedelta(hours=2)).isoformat()))
    await plugin.living.share(now)
    assert [r.get("personal") for r in plugin.store.all("share_receipt")] == ["问近况"]


async def test_old_failed_research_and_skipped_cooldown(plugin):
    p = plugin
    now = web(p)
    item = plan(p, now, True)
    at = now + timedelta(minutes=21)
    p.engine.advance(at)
    with p.store.db:
        p.store.put("research_task", dict(id="skip", autonomous=True, status="无资料", attempts=0, at=now.isoformat()))
        p.store.put("research_task", dict(id=item["id"], autonomous=True, status="失败", attempts=3,
                    at=(now-timedelta(hours=5)).isoformat(), error="超时"))
    world = type(p.world)(p.engine, p.ctx, p.config)
    status = await world.exploration_status(now)
    assert status["used"] == 1 and "下次可检索" not in status["reason"]
    assert p.store.get("research_task", item["id"])["status"] == "无资料"
    p.ctx.llm.generate.return_value = {"success": True, "response":
        '{"activity":"学习做饭","subject":"土豆饼","summary":"想了想做土豆饼的步骤","details":{"感想":"有点想动手试试"},'
        '"enjoyment":2,"importance":4,"score_reason":"感兴趣","completed":true}'}
    await p.continuity.process(at)
    assert "禁止编造" in p.ctx.llm.generate.call_args.args[0]
    assert p.store.get("plan", item["id"])["activity_label"] == "学习做饭"
