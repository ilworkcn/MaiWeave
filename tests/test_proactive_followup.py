"""关心事项与近况、回执、清理的完整流程。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_plugin import plugin


def setup(p):
    now = p.now().replace(hour=12, minute=0, second=0, microsecond=0)
    p.config.proactive.enabled = True
    p.config.proactive.session_ids = ["private"]
    p.config.proactive.start_hour = p.config.proactive.end_hour = 0
    p.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "睡醒了吗？"}))
    p.ctx.send.text.return_value = {"sent": True, "message_id": "followup"}
    p.ctx.db.get.return_value = []
    return now


async def test_sleep_until_due_then_send_once_and_clean(plugin):
    p = plugin
    now = setup(p)
    p.config.proactive.mode = "主动表达"
    await p.identify_person("private", "u", "qq")
    with p.store.db:
        p.store.put("profile", {"id": "p", "session_id": "private", "person_id": "qq:u"})
    p.presence.declare("private", "u", "准备睡觉", now, (now + timedelta(hours=1)).isoformat())
    item = p.continuity.save_thread("起床关心", "用户说下午一点起床", "private", (now + timedelta(hours=1)).isoformat(), now)
    await p.living.share(now)
    p.ctx.send.text.assert_not_awaited()
    await p.living.share(now + timedelta(hours=1))
    p.ctx.send.text.assert_awaited_once()
    assert p.store.get("thread", item["id"])["requested_at"]
    await p.living.share(now + timedelta(hours=3))
    p.ctx.send.text.assert_awaited_once()
    p.continuity.expire_threads(now + timedelta(days=2))
    assert p.store.get("thread", item["id"])["status"] == "expired"
    p.retention.clean(now + timedelta(days=20))
    assert not p.store.all("thread")
    assert not p.store.all("person_state")
    assert not p.store.all("sharing")


async def test_silence_retry_and_revision_ignores_old_receipt(plugin):
    p = plugin
    now = setup(p)
    item = p.continuity.save_thread("问候", "起床后聊聊", "private", now.isoformat(), now)
    await p.living.share(now)
    first = p.store.all("share_receipt")[0]
    with p.store.db:
        p.store.put("share_receipt", {**first, "outcome": "Planner 选择沉默"})
    await p.living.share(now + timedelta(minutes=59))
    assert p.ctx.maisaka.proactive.trigger.await_count == 1
    p.ctx.maisaka.proactive.trigger.return_value = {"success": True, "task_id": "second"}
    await p.living.share(now + timedelta(minutes=60))
    assert p.ctx.maisaka.proactive.trigger.await_count == 2
    updated = p.continuity.save_thread("改到明天", "用户改时间", "private", (now + timedelta(days=1)).isoformat(), now + timedelta(hours=2), item["id"])
    with p.store.db:
        row = p.store.get("share_receipt", "second")
        p.store.put("share_receipt", {**row, "sent_at": now.isoformat(), "outcome": "实际已发送"})
    p.living.settle_shares()
    assert not p.store.get("thread", updated["id"])["requested_at"]
    p.continuity.resolve_thread(item["id"], "private", now)
    await p.living.share(now + timedelta(days=1))
    assert p.ctx.maisaka.proactive.trigger.await_count == 2


async def test_failure_waits_and_expiry_stops_retry(plugin, monkeypatch):
    p = plugin
    now = setup(p)

    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("maiweave.integrations.share_receipts.datetime", TestClock)
    p.config.proactive.mode = "主动表达"
    item = p.continuity.save_thread("问候", "今天聊聊", "private", now.isoformat(), now, expires_at=(now + timedelta(minutes=45)).isoformat())
    p.ctx.maisaka.reply.generate.return_value = {"success": False, "error": "模型请求失败"}
    with pytest.raises(RuntimeError):
        await p.living.share(now)
    await p.living.share(now + timedelta(minutes=10))
    await p.living.share(now + timedelta(hours=1))
    assert p.ctx.maisaka.reply.generate.await_count == 1
    assert p.store.get("thread", item["id"])["status"] == "expired"
    assert not p.living.receipts.sent_times("private", now.tzinfo)


async def test_expression_greeting_uses_native_reply(plugin):
    from test_greetings import prepare
    now = await prepare(plugin)
    plugin.config.proactive.mode = "主动表达"
    plugin.ctx.maisaka.reply = SimpleNamespace(generate=AsyncMock(return_value={"success": True, "text": "晚安，明天聊。"}))
    plugin.ctx.send.text.return_value = {"sent": True, "message_id": "goodnight"}
    await plugin.living.share(now)
    plugin.ctx.maisaka.proactive.trigger.assert_not_awaited()
    plugin.ctx.send.text.assert_awaited_once()
    assert plugin.store.all("share_receipt")[0]["mode"] == "主动表达"


async def test_retry_interval_starts_after_result_and_survives_cleanup(plugin):
    p = plugin
    now = setup(p)
    p.config.proactive.retry_minutes = 60
    with p.store.db:
        p.store.put("share_receipt", {"id": "slow", "session": "private", "record_id": "topic",
            "created": (now - timedelta(minutes=30)).isoformat(), "finished_at": now.isoformat(),
            "outcome": "发送失败", "calls": {}})
    p.config.retention.log_count = 1
    p.retention.clean(now + timedelta(minutes=40))
    assert not p.living.share_ready("topic", "private", now + timedelta(minutes=40))
    assert p.living.share_ready("topic", "private", now + timedelta(minutes=60))


async def test_reload_interrupts_generation_and_recovers_old_running_receipt(plugin):
    import asyncio
    from maiweave.integrations.share_receipts import ShareReceipts
    p = plugin
    now = setup(p)
    started = asyncio.Event()
    async def generating(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    p.ctx.maisaka.reply.generate.side_effect = generating
    task = asyncio.create_task(p.living.receipts.express("private", "问候", {"session": "private", "record_id": "topic"}, now))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = p.store.all("share_receipt")[0]
    assert row["outcome"] == "已中断" and row["finished_at"]
    with p.store.db:
        p.store.put("share_receipt", {**row, "outcome": "生成中"})
    ShareReceipts(p.store, p.ctx)
    assert p.store.get("share_receipt", row["id"])["outcome"] == "已中断"
    p.retention.clean(p.now() + timedelta(days=20))
    assert not p.store.all("share_receipt")


async def test_wallet_notice_recovers_only_new_outgoing_message(plugin):
    from maiweave.integrations.share_receipts import ShareReceipts
    p = plugin
    now = setup(p)
    row = {"id": "express:借款", "record_id": "repayment:画布", "session": "private",
           "topic": "画布的钱还清了", "notice_text": "买画布借的钱都还给你啦", "outcome": "生成中", "history_after": 30, "created": now.isoformat()}
    old = {"id": 30, "user_id": "麦麦", "account_id": "麦麦", "message_id": "旧消息", "timestamp": now.isoformat()}
    echo = {**old, "id": 31, "user_id": "聊天对象"}
    for matching in (False, True):
        with p.store.db:
            p.store.put("share_receipt", row)
        receipts = ShareReceipts(p.store, p.ctx)
        p.ctx.db.get.return_value = [echo, old]
        if matching:
            p.ctx.db.get.return_value.insert(0, {**old, "id": 32, "message_id": "本次消息"})
        await receipts.refresh(now)
        p.ctx.db.get.assert_called_with("Messages", filters={"session_id": "private",
                                        "processed_plain_text": row["notice_text"]}, order_by="-id")
        await receipts.refresh(now)
        recovered = p.store.get("share_receipt", row["id"])
        if matching:
            assert recovered["message_id"] == "本次消息" and recovered["outcome"] == "实际已发送"
            assert len(receipts.sent_times("private", now.tzinfo)) == 1
        else:
            assert recovered["outcome"] == "已中断" and not recovered.get("sent_at")


async def test_morning_contact_and_explicit_appointment(plugin):
    p = plugin
    now = setup(p).replace(hour=6, minute=59)
    cfg = p.config.proactive
    cfg.start_hour, cfg.end_hour, cfg.mode = 7, 23, "主动表达"
    await p.identify_person("private", "u", "qq")
    with p.store.db:
        p.store.put("profile", {"id": "p", "session_id": "private", "person_id": "qq:u", "user_id": "u"})
    previous = (now - timedelta(days=1)).replace(hour=22, minute=46)
    state = p.presence.declare("private", "u", "准备睡觉", previous)
    assert p.engine.time(state["expires_at"]) == now.replace(hour=7, minute=0)
    state = p.presence.declare("private", "u", "准备睡觉", now)
    assert p.engine.time(state["expires_at"]) == now + timedelta(hours=3)
    eight = now.replace(hour=8, minute=0)
    await p.living.share(eight)
    p.ctx.send.text.assert_not_awaited()
    item = p.continuity.save_thread("早餐照片", "早上八点找我", "private", eight.isoformat(), now, agreed_time=True)
    p.presence.declare("private", "u", "准备睡觉", now, now.replace(hour=10).isoformat())
    await p.living.share(eight)
    p.ctx.send.text.assert_not_awaited()
    p.presence.declare("private", "u", "准备睡觉", now)
    await p.living.share(eight)
    p.ctx.send.text.assert_awaited_once()
    assert p.store.get("thread", item["id"])["requested_at"]


async def test_promised_photo_waits_for_breakfast_then_recovers_from_silence(plugin):
    from maiweave.core.models import ExperienceInput

    p = plugin
    now = setup(p).replace(hour=8)
    p.config.diary.chat_images_enabled = p.config.diary.image_service_enabled = True
    item = await p.continuity_tool("save_thread", title="早餐照片", context="明早八点发一张早餐照片",
                                   due_at=now.isoformat(), photo_subject="自己做的早餐", stream_id="private")
    def breakfast(at, chat):
        return p.engine.record_experience(ExperienceInput(summary="早餐做好了", occurred_at=at.isoformat(),
            source="simulated", details={"成品":"番茄面"}, evidence="完成早餐"), chat, now)

    breakfast(now - timedelta(days=1), "private")
    breakfast(now, "other")
    await p.living.share(now)
    p.ctx.maisaka.proactive.trigger.assert_not_awaited()
    breakfast(now, "private")
    await p.living.share(now)
    receipt, = p.store.all("share_receipt")
    assert receipt["photo_intro"]
    assert "早餐做好了" in receipt["photo_caption"]
    p.chat_context.proactive_turns.add("private")
    reply = await p.reply_context(session_id="private", extra_prompt="", request_type="maisaka.replyer")
    assert reply["modified_kwargs"]["extra_prompt"].endswith(receipt["photo_caption"])
    p.store.put("share_receipt", {**receipt, "outcome":"Planner 选择沉默", "finished_at":now.isoformat()})
    p.life_images.send = AsyncMock(return_value={"message_id":"photo-local", "sent_at":now.isoformat()})
    await p.living.share(now + timedelta(seconds=1))
    p.life_images.send.assert_awaited_once()
    retry = now + timedelta(minutes=p.config.proactive.retry_minutes)
    await p.living.share(retry)
    await p.living.share(retry + timedelta(minutes=1))
    p.life_images.send.assert_awaited_once()
    assert p.store.get("thread", item["id"])["status"] == "resolved"
    sent = next(r for r in p.store.all("share_receipt") if r.get("image_message_id"))
    assert sent["record_id"] == p.living.thread_key(item) and sent["image_message_id"] == "photo-local"


async def test_missing_photo_leaves_other_threads_available(plugin):
    now = setup(plugin)
    plugin.config.proactive.mode = "主动表达"
    missing = plugin.continuity.save_thread("拍照", "发早餐照片", "private", now.isoformat(), now, photo_subject="早餐")
    other = plugin.continuity.save_thread("提醒", "别忘带伞", "private", now.isoformat(), now, agreed_time=True)
    await plugin.living.share(now)
    receipt, = plugin.store.all("share_receipt")
    assert receipt["thread_id"] == other["id"]
    assert not plugin.store.get("thread", missing["id"])["requested_at"]


@pytest.mark.parametrize("silent", [False, True])
async def test_photo_after_intro_in_same_cycle(plugin, monkeypatch, silent):
    from maiweave.core.models import ExperienceInput
    now = setup(plugin)
    plugin.now = lambda: now
    plugin.config.diary.chat_images_enabled = plugin.config.diary.image_service_enabled = True
    created = now - timedelta(hours=16)
    item = plugin.continuity.save_thread("发手工照片", "明早发今晚做好的手工照片", "private", now.isoformat(), created, photo_subject="手工")
    event = plugin.engine.record_experience(ExperienceInput(summary="做完手工小兔", source="simulated",
        occurred_at=created.isoformat(), evidence="做完了"), "private", now)
    plugin.life_images.send = AsyncMock(return_value={"message_id":"picture","sent_at":now.isoformat()})
    async def planner_done(seconds):
        row, = plugin.store.all("share_receipt")
        result = {"outcome": "Planner 选择沉默", "finished_at": now.isoformat()} if silent else {
            "outcome": "实际已发送", "sent_at": now.isoformat()}
        plugin.store.put("share_receipt", {**row, **result})
    monkeypatch.setattr("maiweave.plugin.asyncio.sleep", planner_done)
    await plugin.share_cycle(now)
    assert plugin.life_images.send.await_args.args[0] == event["id"]
    assert plugin.store.get("thread", item["id"])["status"] == "resolved"
    await plugin.living.share(now + timedelta(minutes=10))
    plugin.life_images.send.assert_awaited_once()


@pytest.mark.parametrize("request_name, meal", [("午饭", "午餐"), ("晚餐", "晚饭"), ("早餐", "早饭")])
def test_meal_photo_matches_the_requested_day(plugin, request_name, meal):
    from maiweave.core.models import ExperienceInput
    now = setup(plugin)
    plugin.config.diary.chat_images_enabled = plugin.config.diary.image_service_enabled = True
    yesterday = now - timedelta(days=1)
    for at in (yesterday, now):
        event = plugin.engine.record_experience(ExperienceInput(summary=f"吃了{meal}", source="simulated",
            occurred_at=at.isoformat(), evidence="用餐结束"), "private", now)
        photo = plugin.life_images.promised_subject("private", request_name, now, now,
            context=f"今晚约好明天拍{request_name}", created=yesterday)
        assert photo == (event if at == now else None)


async def test_caption_cannot_close_the_photo_thread(plugin):
    now = setup(plugin)
    task = "proactive:ilworkcn.maiweave:1234"
    plugin.living.receipts.accept(task, {"session": "private", "photo_intro": True}, now)
    trigger = {"item_type": "UserMessageItem", "parts": [{"type": "text", "text":
        f'<plugin_proactive_task id="{task}" plugin_id="ilworkcn.maiweave">'}]}
    tools = [{"function": {"name": name}} for name in ("reply", "stop", "maiweave_continuity", "maiweave_show_life")]
    result = await plugin.planner_context(session_id="private", items=[trigger], tool_definitions=tools)
    assert [t["function"]["name"] for t in result["modified_kwargs"]["tool_definitions"]] == ["reply", "stop"]
    result = await plugin.planner_receipt("private", [{"item_type": "FunctionCallItem",
        "tool_call": {"func_name": "maiweave_continuity", "call_id": "close", "args": {"action": "close"}}}])
    assert result["modified_kwargs"]["output_items"] == []
    assert plugin.living.intro_finished(plugin.store.get("share_receipt", task))


def test_recent_craft_photo_uses_work_finished_before_promise(plugin):
    from maiweave.core.models import ExperienceInput
    now = setup(plugin).replace(hour=8)
    plugin.config.diary.chat_images_enabled = plugin.config.diary.image_service_enabled = True
    created = now - timedelta(hours=10)
    def craft(at):
        return plugin.engine.record_experience(ExperienceInput(summary="做好毛线兔", source="simulated",
            occurred_at=at.isoformat(), evidence="手工完成"), "private", now)
    first = craft(created - timedelta(minutes=5))
    craft(now - timedelta(minutes=5))
    photo = plugin.life_images.promised_subject("private", "刚做的毛线兔", now, now,
        context="明早把刚做的毛线兔发我", created=created)
    assert photo["id"] == first["id"]


@pytest.mark.parametrize("status", ["忙碌", "外出"])
async def test_busy_still_receives_explicit_appointment(plugin, status):
    now = setup(plugin)
    plugin.config.proactive.mode = "主动表达"
    await plugin.identify_person("private", "u", "qq")
    plugin.store.put("profile", {"id":"p","person_id":"qq:u","session_id":"private","user_id":"u"})
    item = plugin.continuity.save_thread("带伞", "三点提醒我带伞", "private", now.isoformat(), now, agreed_time=True)
    plugin.presence.declare("private", "u", "免打扰", now, (now + timedelta(hours=1)).isoformat())
    await plugin.living.share(now)
    plugin.ctx.send.text.assert_not_awaited()
    plugin.presence.declare("private", "u", "空闲", now)
    plugin.presence.declare("private", "u", status, now, (now + timedelta(hours=1)).isoformat())
    await plugin.living.share(now)
    await plugin.living.share(now + timedelta(minutes=1))
    plugin.ctx.send.text.assert_awaited_once()
    assert plugin.store.get("thread", item["id"])["requested_at"]


@pytest.mark.parametrize("bare", [False, True])
async def test_express_caption_belongs_to_delivered_photo(plugin, bare):
    from maiweave.core.models import ExperienceInput
    now = setup(plugin)
    plugin.config.proactive.mode = "主动表达"
    plugin.config.diary.chat_images_enabled = plugin.config.diary.image_service_enabled = True
    plugin.ctx.maisaka.reply.generate.return_value = {"success":True,"text":"兔耳朵有点歪，嘿嘿。"}
    plugin.continuity.save_thread("拍手工", "给我看毛线兔" + ("，只要照片" if bare else ""),
        "private", now.isoformat(), now, agreed_time=True, photo_subject="毛线兔")
    plugin.engine.record_experience(ExperienceInput(summary="做了只毛线兔", source="simulated",
        occurred_at=now.isoformat(), evidence="手工完成"), "private", now)
    plugin.life_images.send = AsyncMock(return_value={"message_id":"pic","sent_at":now.isoformat()})
    await plugin.living.share(now)
    await plugin.living.share(now + timedelta(minutes=1))
    plugin.life_images.send.assert_awaited_once()
    assert plugin.ctx.send.text.await_count == int(not bare)
    receipt, = plugin.store.all("share_receipt")
    assert receipt.get("sent_text") == (None if bare else "兔耳朵有点歪，嘿嘿。")


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_quiet_period_without_profile(plugin, mode):
    p = plugin
    now = setup(p)
    p.config.proactive.mode = mode
    await p.identify_person("private", "u", "qq")
    p.presence.receive("private", "u", "今天别主动给我发消息", now)
    p.presence.receive("private", "u", "刚才那件事呢", now + timedelta(minutes=1))
    pause = await p.presence.pause("private", now + timedelta(minutes=2))
    assert pause["status"] == "免打扰"
    assert p.engine.time(pause["expires_at"]).hour == 0
    assert not await p.presence.pause("private", now + timedelta(hours=12))
    p.continuity.save_thread("带伞", "提醒带伞", "private", now.isoformat(), now, agreed_time=True)
    for minute in (2, 12, 22):
        await p.living.share(now + timedelta(minutes=minute))
    p.ctx.llm.generate.assert_not_awaited()
    p.ctx.maisaka.reply.generate.assert_not_awaited()
    p.ctx.maisaka.proactive.trigger.assert_not_awaited()
    p.presence.receive("private", "u", "现在可以联系我了", now + timedelta(minutes=23))
    assert not await p.presence.pause("private", now + timedelta(minutes=23))


@pytest.mark.parametrize("mode", ["主动表达", "自然交流"])
async def test_paused_image_expires(plugin, mode):
    p = plugin
    now = setup(p)
    p.config.diary.chat_images_enabled = True
    await p.identify_person("private", "u", "qq")
    p.presence.declare("private", "u", "免打扰", now, (now + timedelta(minutes=30)).isoformat())
    p.life_images.send = AsyncMock(return_value={"message_id": "fresh"})
    for key, minutes in (("old", 0), ("new", 1)):
        sent = (now + timedelta(minutes=minutes)).isoformat()
        p.store.put("share_receipt", {"id": key, "session": "private", "mode": mode, "sent_at": sent,
                    "outcome": "实际已发送", "image_requested": True, "experience_id": key})
    await p.living.share_images(now + timedelta(minutes=10))
    p.life_images.send.assert_not_awaited()
    for minutes in (30, 180):
        await p.living.share_images(now + timedelta(minutes=minutes))
    assert p.store.get("share_receipt", "old")["image_delivery"] == "已跳过"
    assert p.store.get("share_receipt", "new")["image_message_id"] == "fresh"
    p.life_images.send.assert_awaited_once()
