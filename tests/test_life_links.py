"""主动联系、私聊经历和家庭收支的联动。"""
from datetime import timedelta
import json

import pytest

from test_plugin import plugin
from test_proactive_modes import prepare
from test_share_recipient import recipient_setup
from maiweave.core.models import PrivateMoment


def test_due_does_not_delay_regular_check(plugin):
    p = plugin
    now = p.now()
    assert p.share_wakeup(now) is None
    due = now + timedelta(minutes=1)
    row = p.continuity.save_thread("早餐", "八点联系", "a", due.isoformat(), now, agreed_time=True)
    assert p.share_wakeup(now) == set()
    assert p.next_share_check == due
    assert p.share_wakeup(due) == {"a"}
    assert p.share_wakeup(due) == set()
    later = due + timedelta(minutes=3)
    p.continuity.save_thread("早餐", "改到八点三分", "a", later.isoformat(), now, row["id"], agreed_time=True)
    assert p.share_wakeup(later) == {"a"}
    assert p.share_wakeup(now + timedelta(minutes=10)) is None


async def test_failure_does_not_block_another_session(plugin, monkeypatch):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.session_ids = ["chat-a", "chat-b"]
    p.config.proactive.group_enabled = True
    p.config.proactive.mode = "自然交流"
    for session in p.config.proactive.session_ids:
        p.continuity.save_thread("早餐", "联系", session, now.isoformat(), now, agreed_time=True)

    async def trigger(session, *args, **kwargs):
        if session == "chat-a":
            raise TimeoutError()
        return {"success": True, "task_id": "ok"}

    p.ctx.maisaka.proactive.trigger.side_effect = trigger
    await p.living.share(now)
    assert p.store.get("share_receipt", "ok")["session"] == "chat-b"
    assert p.ctx.maisaka.proactive.trigger.await_count == 2


async def private_setup(p, now):
    await recipient_setup(p)
    p.chat_context.kinds["chat-a"] = "private"
    with p.store.db:
        p.store.put("profile", {"id": "p", "user_id": "alice", "session_id": "chat-a",
                                "intimacy_mode": "manual", "intimacy": 2})
    msgs = [{"时间": now.isoformat(), "角色本人": False, "发言人ID": "alice", "内容": "下午面试，给毛线兔取名叫小团子吧"},
            {"时间": now.isoformat(), "角色本人": True, "发言人ID": "bot", "内容": "那就叫小团子"}]
    moments = [PrivateMoment(kind="关心", title="面试", index=1, due_at=(now+timedelta(hours=1)).isoformat()),
               PrivateMoment(kind="共同经历", title="小团子", index=1, reply_index=2)]
    for _ in range(2):
        p.chat_schedule.save_moments(moments, msgs, "chat-a", "alice", [], now)
    return msgs


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_care_once_and_scope(plugin, monkeypatch, mode):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.mode = mode
    await private_setup(p, now)
    assert len(p.store.all("thread")) == 1
    assert len([r for r in p.store.all("experience") if "共同经历" in r["details"]]) == 1
    assert "小团子" in str(p.chat_context.build("chat-a", text="小团子呢？", stage="回复"))
    assert "小团子" not in str(p.chat_context.build("chat-b", text="上次呢？", stage="回复"))
    due = now + timedelta(hours=1)
    await p.living.share(due)
    receipt, = p.store.all("share_receipt")
    assert "面试" in receipt["topic"]
    assert not receipt.get("plan_promise")
    if mode == "主动表达":
        assert p.store.all("thread")[0]["status"] == "resolved"
    await p.living.share(due)
    assert len(p.store.all("share_receipt")) == 1


async def test_answered_before_followup(plugin):
    p = plugin
    now = p.now()
    msgs = await private_setup(p, now)
    msgs[0]["内容"] = "面试通过了"
    now += timedelta(minutes=15)
    msgs[0]["时间"] = now.isoformat()
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({
        "moments": [{"kind":"回应","title":"面试","index":1}]}, ensure_ascii=False)}
    p.ctx.llm.generate.side_effect = None
    await p.chat_schedule._apply_chat("chat-a", now, msgs[::-1])
    assert p.store.all("thread")[0]["status"] == "resolved"


async def test_food_batches_and_cashflow(plugin):
    p = plugin
    wallet = p.engine.wallet
    now = p.now()
    with p.store.db:
        p.store.put("runtime", {"id":"pantry","raw":0,"ready":0})
        for i, (title, food, bought) in enumerate([("买番茄", "", 1), ("番茄汤", "做好留餐", 0), ("喝汤", "吃留餐", 0)]):
            p.store.put("experience", {"id":str(i), "details":{}})
            plan = {"title":title, "food":food, "groceries":bought, "experience_id":str(i)}
            wallet.settle_food(plan)
            wallet.settle_food(plan)
            if i == 1:
                assert wallet.pantry_notes() == {"raw":[], "ready":["番茄汤"]}
        wallet._post("工钱:test", 100, "兼职", now)
        wallet._post("消费:test", -8, "早餐", now)
        wallet._post("消费:old", -5, "上月", now.replace(day=1)-timedelta(days=1))
    assert wallet.pantry_notes() == {"raw":[], "ready":[]}
    assert p.wallet_summary()["month_flow"] == {"income":100,"spent":8}


@pytest.mark.parametrize("reason", ["忙碌", "免打扰", "冷却", "满额", "降级", "群聊", "换人", "待核对"])
async def test_care_boundaries(plugin, monkeypatch, reason):
    p = plugin
    now = prepare(p, monkeypatch)
    await private_setup(p, now)
    due = now + timedelta(hours=1)
    if reason in {"忙碌", "免打扰"}:
        with p.store.db:
            p.store.put("identity", {"id":"chat-a:alice","session_id":"chat-a","user_id":"alice","person_id":"qq:alice"})
        p.presence.declare("chat-a", "alice", reason, now, (due+timedelta(hours=1)).isoformat())
    if reason == "满额":
        p.config.proactive.daily_limit = 0
    if reason == "冷却":
        monkeypatch.setattr(p.living.receipts,"sent_times",lambda *_:[due - timedelta(minutes=1)])
    if reason == "降级":
        with p.store.db:
            p.store.put("profile", {**p.store.get("profile","p"),"intimacy":1})
    if reason == "群聊":
        await recipient_setup(p,group=True)
    if reason == "换人":
        p.ctx.chat.get_all_streams.return_value[0]["user_id"] = "bob"
    if reason == "待核对":
        p.chat_schedule.mark("chat-a", due, "alice")
    await p.living.share(due)
    assert not any(r.get("thread_id") for r in p.store.all("share_receipt"))


async def test_answer_during_generation(plugin, monkeypatch):
    p = plugin
    now = prepare(p, monkeypatch)
    await private_setup(p, now)
    due = now + timedelta(hours=1)

    async def answer(*args, **kwargs):
        p.chat_schedule.mark("chat-a", due, "alice")
        return {"success": True, "text": "面试如何？"}

    p.ctx.maisaka.reply.generate.side_effect = answer
    await p.living.share(due)
    p.ctx.send.text.assert_not_awaited()
    assert p.store.all("thread")[0]["status"] == "open"


async def test_early_check_skips_unrelated_chats(plugin, monkeypatch):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.group_enabled = True
    p.config.proactive.session_ids = ["chat-a","chat-b"]
    p.continuity.save_thread("给你报信", "报信", "chat-b", now.isoformat(), now, agreed_time=True)
    await p.living.share(now, due_sessions={"chat-b"})
    receipt, = p.store.all("share_receipt")
    assert receipt["session"] == "chat-b"
    p.ctx.llm.generate.assert_not_awaited()


def test_malformed_optional_moments_keep_promises():
    from maiweave.core.models import ChatArrangements
    value = ChatArrangements.model_validate({"moments":[{"kind":"重要小事"}],
        "promises":[{"plan_id":"a","when":"completion","action":"promise","evidence":"下班说"}]})
    assert not value.moments and value.promises[0].plan_id == "a"


async def test_concurrent_wallet_claim(plugin):
    import asyncio
    p = plugin
    now = p.now().replace(hour=12)
    w = p.engine.wallet
    w.need("毛线", w.account()["balance"] + 8, "", now)
    stale, = w.pending(now)
    for session, user in [("a", "u"), ("b", "v")]:
        p.store.put("profile", dict(id=session, session_id=session, user_id=user, intimacy=3, intimacy_mode="manual"))
    p.config.proactive.enabled = p.config.proactive.group_enabled = True
    p.config.proactive.mode = "自然交流"

    async def streams(**kwargs):
        await asyncio.sleep(0)
        return [dict(stream_id=s, user_id=u, platform="internal") for s, u in [("a", "u"), ("b", "v")]]

    async def trigger(session, *args, **kwargs):
        return {"success": True, "task_id": "task-" + session}

    p.ctx.chat.get_all_streams.side_effect = streams
    p.ctx.maisaka.proactive.trigger.side_effect = trigger
    await p.living.share(now)
    call, = p.ctx.maisaka.proactive.trigger.await_args_list
    owner = w.pending(now)[0]["session"]
    assert owner == call.args[0]
    assert not w.notice(stale, "c", "w")
    assert w.pending(now)[0]["session"] == owner


def test_shared_moment_window_and_named_recall(plugin):
    from maiweave.core.models import ExperienceInput
    p = plugin
    now = p.now()
    ids = []
    for i in range(42):
        title = ["旧事", "小团子", *(["昨天看花"] * 39), "另一人的故事"][i]
        event = p.engine.record_experience(ExperienceInput(summary=title, occurred_at=(now - timedelta(days=250-i)).isoformat(),
            source="observed", details={"共同经历": "取名"}, evidence=title), "b" if i == 41 else "a", now)
        ids.append(event["id"])
    p.chat_context.kinds["a"] = "private"
    context = str(p.chat_context.build("a", text="昨天说的小团子后来呢", stage="回复"))
    assert "小团子" in context.split("一起经历过", 1)[1][:80]
    assert "另一人的故事" not in context
    assert set(p.retention.collect(now)[0]["experience"]) == {ids[0]}


async def test_due_retry_after_pending_without_unrelated_shares(plugin, monkeypatch):
    from unittest.mock import AsyncMock
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.group_enabled = True
    assert p.share_wakeup(now) is None
    due = now + timedelta(minutes=1)
    p.continuity.save_thread("旧诗集", "下班给你讲", "chat-a", due.isoformat(), now, agreed_time=True)
    p.store.put("runtime", {"id": "chat_schedule:chat-a", "pending": True})
    images = AsyncMock()
    monkeypatch.setattr(p.living, "share_images", images)
    assert p.share_wakeup(due) == {"chat-a"}
    await p.share_cycle(due, due_sessions={"chat-a"})
    p.ctx.send.text.assert_not_awaited()
    p.store.put("runtime", {"id": "chat_schedule:chat-a", "pending": False})
    for seconds in (10, 30, 59):
        assert p.share_wakeup(due + timedelta(seconds=seconds)) == set()
        assert p.next_share_check == due + timedelta(minutes=1)
    later = due + timedelta(minutes=1)
    assert p.share_wakeup(later) == {"chat-a"}
    await p.share_cycle(later, due_sessions={"chat-a"})
    p.ctx.send.text.assert_awaited_once()
    images.assert_not_awaited()
    assert p.share_wakeup(later + timedelta(minutes=1)) == set()


@pytest.mark.parametrize("text", ["好了吗", "图好了吗？", "晚饭好了吗"])
async def test_progress_preserves_original_request(plugin, text):
    p = plugin
    p.config.diary.chat_images_enabled = True
    p.config.life.schedule_enabled = False
    images = p.life_images
    images.pending_requests.add(("a", "dish"))
    original = ("request", "让我看看那道菜")
    images.private_requests["a"] = original
    images.turn_notes["a"] = (*original, "准备中", "发送")
    p.ctx.send.text.return_value = {"sent": True}
    await p.management_message({"session_id": "a", "processed_plain_text": text, "message_info": {}})
    items = [{"item_type": "UserMessageItem", "parts": [
        {"type": "text", "text": f'<message msg_id="progress">{text}</message>'}]}]
    await p.planner_context(session_id="a", items=items, tool_definitions=[])
    if text.startswith("晚饭"):
        assert "a" not in images.private_requests
    else:
        assert images.private_requests["a"] == original
        assert images.turn_notes["a"][3] == "进度"


async def test_same_chat_new_promise_does_not_bypass_retry(plugin, monkeypatch):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.group_enabled = True
    p.share_wakeup(now)
    due = now + timedelta(minutes=1)
    first = p.continuity.save_thread("讲旧诗集", "下班再讲", "chat-a", due.isoformat(), now, agreed_time=True)
    other = due + timedelta(seconds=20)
    second = p.continuity.save_thread("提醒拿伞", "出门带伞", "chat-a", other.isoformat(), now, agreed_time=True)
    p.store.put("runtime", {"id": "chat_schedule:chat-a", "pending": True})
    await p.share_cycle(due, due_sessions=p.share_wakeup(due))
    assert p.next_share_check == other
    p.store.put("runtime", {"id": "chat_schedule:chat-a", "pending": False})
    await p.share_cycle(other, due_sessions=p.share_wakeup(other))
    receipt, = p.store.all("share_receipt")
    assert receipt["thread_id"] == second["id"]
    assert p.next_share_check == due + timedelta(minutes=1)
    later = due + timedelta(minutes=1)
    await p.share_cycle(later, due_sessions=p.share_wakeup(later))
    assert [r["thread_id"] for r in p.store.all("share_receipt")] == [second["id"], first["id"]]


async def test_missing_breakfast_waits_for_regular_check(plugin, monkeypatch):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.group_enabled = True
    p.config.diary.chat_images_enabled = p.config.diary.image_service_enabled = True
    p.share_wakeup(now)
    due = now + timedelta(minutes=1)
    p.continuity.save_thread("拍早餐", "早餐照发给我", "chat-a", due.isoformat(), now, agreed_time=True, photo_subject="早餐")
    await p.share_cycle(due, due_sessions=p.share_wakeup(due))
    for seconds in range(10, 540, 10):
        assert p.share_wakeup(due + timedelta(seconds=seconds)) == set()
        assert p.next_share_check == now + timedelta(minutes=10)
    assert sum("早餐" in r["reason"] for r in p.living.share_decisions) == 1
    assert p.share_wakeup(now + timedelta(minutes=10)) is None


async def test_receipt_retry_spans_regular_check(plugin, monkeypatch):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.group_enabled = True
    p.share_wakeup(now)
    due = now + timedelta(minutes=9, seconds=40)
    p.continuity.save_thread("回信", "到点给你回信", "chat-a", due.isoformat(), now, agreed_time=True)
    p.store.put("share_receipt", {"id": "busy", "session": "chat-a", "outcome": "生成中",
                                  "created": now.isoformat(), "record_id": "previous"})
    await p.share_cycle(due, due_sessions=p.share_wakeup(due))
    regular = now + timedelta(minutes=10)
    assert p.next_share_check == regular
    assert p.share_wakeup(regular) is None
    await p.share_cycle(regular)
    p.store.delete("share_receipt", "busy")
    assert p.next_share_check == due + timedelta(minutes=1)
    assert p.share_wakeup(due + timedelta(seconds=59)) == set()
    assert p.share_wakeup(due + timedelta(minutes=1)) == {"chat-a"}


def save_joke(p, now, session="chat-a", user="alice"):
    messages = [{"时间": (now - timedelta(minutes=2)).isoformat(), "角色本人": False,
                 "发言人ID": user, "内容": "你这煎蛋是锅底天文台开张了"},
                {"时间": (now - timedelta(minutes=1)).isoformat(), "角色本人": True,
                 "发言人ID": "bot", "内容": "今天预报局部溏心"}]
    moment = PrivateMoment(kind="共同笑点", title="煎蛋叫锅底天文台", index=1, reply_index=2)
    p.chat_schedule.save_moments([moment], messages, session, user, [], now)


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_playful_share_uses_local_joke_once(plugin, monkeypatch, mode):
    p = plugin
    now = prepare(p, monkeypatch)
    await recipient_setup(p)
    p.config.proactive.mode = mode
    p.store.put("profile", {"id": "p", "user_id": "alice", "session_id": "chat-a",
                            "intimacy_mode": "manual", "intimacy": 2})
    for r in p.store.all("experience"):
        p.store.put("experience", {**r, "summary": "今天的煎蛋像日食", "share_point": "咬了一口，变成月牙了"})
    save_joke(p, now)
    save_joke(p, now)
    assert len(p.store.shared_moments("chat-a")) == 1
    p.ctx.llm.generate.side_effect = None
    p.ctx.llm.generate.return_value = {"success": True, "response": '{"send":true,"playful":true,"reason":"接上次的梗"}'}
    await p.living.share(now)
    target = p.ctx.maisaka.reply.generate if mode == "主动表达" else p.ctx.maisaka.proactive.trigger
    for prompt in (p.ctx.llm.generate.await_args.args[0], target.await_args.args[1]):
        assert "锅底天文台" in prompt
    row, = p.store.all("share_receipt")
    assert row["playful"] and row["experience_id"] != p.store.shared_moments("chat-a")[0]["id"]
    assert "_joke" not in p.store.get("experience", row["experience_id"])
    assert p.ctx.llm.generate.await_count == target.await_count == 1


@pytest.mark.parametrize("kind", ["work", "study"])
def test_shift_banter_after_finishing(plugin, kind):
    from maiweave.core.models import ExperienceInput, PlanInput

    p = plugin
    now = p.now()
    save_joke(p, now)
    p.chat_context.kinds["chat-a"] = "private"
    p.chat_context.speakers["chat-a"] = "alice"
    p.store.put("profile", {"id": "p", "user_id": "alice", "session_id": "chat-a",
                            "intimacy_mode": "manual", "intimacy": 2})
    p.engine.record_experience(ExperienceInput(summary="校对完了", occurred_at=(now - timedelta(hours=2)).isoformat(),
        source="observed", details={"手头工作": "校对"}, evidence="校对完了"), "chat-a", now)
    prompt = p.chat_context.build("chat-a", text="煎蛋怎么样", stage="回复")
    assert "刚才的进展：校对完了" in prompt
    assert "闲聊口吻" in prompt and "锅底天文台" in prompt

    shift = p.engine.create_plan(PlanInput(title="校对", start=now.isoformat(),
        end=(now + timedelta(minutes=30)).isoformat(), kind=kind), "", now)
    p.store.put("plan", {**shift, "routine_id": "weekly"})
    prompt = p.chat_context.build("chat-a", text="煎蛋怎么样", stage="回复")
    assert "闲聊口吻" not in prompt and "锅底天文台" not in prompt


async def test_numeric_recipient_keeps_private_joke(plugin):
    p = plugin
    await recipient_setup(p)
    p.ctx.chat.get_all_streams.return_value[0]["user_id"] = 42
    p.store.put("profile", {"id": "p", "user_id": "42", "session_id": "chat-a",
                            "intimacy_mode": "manual", "intimacy": 2})
    save_joke(p, p.now(), user="42")
    recipient, _, user = await p.living.local_recipient("chat-a")
    assert user == "42" and recipient["有效亲密度"] == 2
    assert p.store.shared_moments("chat-a", user=user)


def test_shared_jokes_require_same_person_closeness_and_topic(plugin):
    p = plugin
    now = p.now()
    save_joke(p, now)
    p.config.context.private_chars = 1200
    p.chat_context.kinds["chat-a"] = "private"
    p.chat_context.speakers["chat-a"] = "alice"
    for kind, level, user, topic, match in [
        ("private", 2, "alice", "昨天煎蛋怎么样", True),
        ("private", 2, "alice", "昨天工作怎么样", False),
        ("private", 2, "other", "昨天煎蛋怎么样", False),
        ("private", 1, "alice", "昨天煎蛋怎么样", False),
        ("group", 3, "alice", "昨天煎蛋怎么样", False),
    ]:
        p.store.put("profile", {"id": "p", "user_id": user, "session_id": "chat-a",
                                "intimacy_mode": "manual", "intimacy": level})
        p.chat_context.kinds["chat-a"] = kind
        p.chat_context.speakers["chat-a"] = user
        text = p.chat_context.build("chat-a", text=topic, stage="回复")
        assert ("锅底天文台" in text) == match
        assert len(text) <= 1200
        audience = {"场景": "私聊" if kind == "private" else "群聊", "有效亲密度": level}
        item = {**p.store.shared_moments("chat-a")[0], "summary": topic, "importance": 8, "details": {}}
        candidate, = p.living.share_candidates([item], "chat-a", now, audience, user=user)
        assert ("_joke" in candidate) == match


@pytest.mark.parametrize("change", [{"energy": 28}, {"stress": 70}, {"mood": -20}, {"missed": True}])
async def test_playful_decision_respects_state_and_actual_engagement(plugin, change):
    now = plugin.now()
    if "missed" in change:
        for i in (1, 2):
            plugin.store.put("share_receipt", {"id": str(i), "session": "a", "playful": True,
                "sent_at": (now - timedelta(hours=i)).isoformat(), "observed_at": now.isoformat()})
    else:
        plugin.store.put("state", {**plugin.engine.state(), **change})
    plugin.ctx.llm.generate.side_effect = None
    plugin.ctx.llm.generate.return_value = {"success": True, "response": '{"send":true,"playful":true,"reason":"有新鲜事"}'}
    decision = await plugin.living.receipts.decide("a", ["新发现"], now, plugin.config)
    assert decision.send and not decision.playful
    assert "playful=true" not in plugin.ctx.llm.generate.await_args.args[0]
    if "missed" in change:
        plugin.store.put("share_receipt", {**plugin.store.get("share_receipt", "1"), "topic_echo": True})
        assert (await plugin.living.receipts.decide("a", ["新发现"], now, plugin.config)).playful
    else:
        assert "闲聊口吻" not in plugin.chat_context.build("a", text="最近怎么样", stage="回复")


async def test_jokes_stay_out_of_proactive_and_service_prompts(plugin):
    p = plugin
    now = plugin.now()
    await recipient_setup(p)
    p.chat_context.kinds["chat-a"] = "private"
    p.chat_context.speakers["chat-a"] = "alice"
    p.chat_context.messages["chat-a"] = p.chat_context.topics["chat-a"] = "煎蛋"
    p.store.put("profile", {"id": "p", "user_id": "alice", "session_id": "chat-a",
                            "intimacy_mode": "manual", "intimacy": 2})
    save_joke(p, now)
    for proactive, request, expected in [(False, "maisaka.replyer", True), (True, "maisaka.replyer", False),
                                         (False, "plugin.replyer", False)]:
        p.chat_context.proactive_turns = {"chat-a"} if proactive else set()
        data = await p.reply_context(session_id="chat-a", request_type=request, extra_prompt="")
        prompt = data["modified_kwargs"]["extra_prompt"]
        assert ("闲聊口吻" in prompt) == expected
        assert ("锅底天文台" in prompt) == expected


def test_laughter_alone_does_not_make_an_inside_joke(plugin):
    now = plugin.now()
    lines = [{"时间": now.isoformat(), "角色本人": False, "发言人ID": "alice", "内容": "哈哈哈！"},
             {"时间": now.isoformat(), "角色本人": True, "发言人ID": "bot", "内容": "这次是日偏食"}]
    moment = PrivateMoment(kind="共同笑点", title="日偏食", index=1, reply_index=2)
    plugin.chat_schedule.save_moments([moment], lines, "chat-a", "alice", [], now)
    assert not plugin.store.shared_moments("chat-a")


def test_old_alias_survives_replay_and_cleanup(plugin):
    p = plugin
    c = p.chat_context
    c.kinds["a"], c.speakers["a"] = "private", "friend"
    p.store.put("profile", {"id":"friend", "user_id":"friend", "session_id":"a",
                            "intimacy_mode":"manual", "intimacy":2})
    now = p.now()
    old = now - timedelta(days=210)
    def remember(at):
        lines = [{"角色本人":False, "时间":at.isoformat(), "发言人ID":"friend", "内容":"焦圈圈叫什么？"},
                 {"角色本人":True, "时间":at.isoformat(), "发言人ID":"bot", "内容":"锅底天文台开张了"}]
        p.chat_schedule.save_moments([PrivateMoment(kind="共同笑点", index=1, reply_index=2,
            title="锅底天文台开张了", keywords=["焦圈圈", "编造的别名"])], lines, "a", "friend", [], now)
    remember(old)
    first, = p.store.shared_moments("a")
    assert first["details"]["关联词"] == "焦圈圈"
    with p.store.db:
        for i in range(3000):
            p.store.put("experience", {**first, "occurred_at":(old + timedelta(minutes=i+1)).isoformat(),
                "id":str(i), "summary":f"新玩笑{i}", "details":{"共同经历":"friend"}})
    p.config.context.private_chars = 1200
    for stage in ("Planner", "回复"):
        text = c.build("a", text="焦圈圈呢", stage=stage)
        assert "锅底天文台" in text and "焦圈圈" in text and len(text) <= 1200
    assert "锅底天文台" not in c.build("a", text="好难过，焦圈圈呢")
    assert first["id"] in p.retention.collect(now)[0]["experience"]
    remember(now)
    p.retention.clean(now)
    assert p.store.count("experience") == 40
    assert "锅底天文台" in c.build("a", text="焦圈圈呢")
    assert "锅底天文台" not in c.build("a", text="锅底")
    assert "锅底天文台" in c.build("a", text="锅底天文台呢")
    c.speakers["a"] = "other"
    assert "锅底天文台" not in c.build("a", text="焦圈圈呢")


def test_group_moments_scoped_and_addressed(plugin):
    p = plugin
    c = p.chat_context
    c.kinds.update(g="group", h="group")
    c.speakers.update(g="alice", h="alice")
    now = p.now()
    save_joke(p, now, "g")
    assert "锅底天文台" in c.build("g", text="煎蛋")
    assert "锅底天文台" not in c.build("h", text="煎蛋")
    c.speakers["g"] = "bob"
    assert "锅底天文台" not in c.build("g", text="今天煎蛋")
    lines = [{"角色本人":False, "时间":now.isoformat(), "发言人ID":"alice", "内容":"兔子取名吧"},
             {"角色本人":False, "时间":now.isoformat(), "发言人ID":"bob", "内容":"兔子叫小圆吧"},
             {"角色本人":True, "时间":now.isoformat(), "发言人ID":"bot", "内容":"好，叫小圆"}]
    p.chat_schedule.save_moments([PrivateMoment(kind="共同经历", index=1, reply_index=3,
        title="兔子叫小圆", group_wide=True)], lines, "g", "bob", [], now)
    c.speakers["g"] = "charlie"
    assert "小圆" in c.build("g", text="兔子叫什么")
    assert "小圆" not in c.build("h", text="兔子叫什么")
    c.kinds["g"] = "private"
    assert "小圆" not in c.build("g", text="兔子叫什么")
    c.kinds["g"] = "group"
    feedback = PrivateMoment(kind="群聊反馈", title="鼓励", index=1)
    lines[0]["内容"] = "好棒"
    for tagged, expected in ((False, 0), (True, 1), (True, 1)):
        lines[0]["提到角色"] = tagged
        p.chat_schedule.save_moments([feedback], lines, "g", "alice", [], now)
        assert p.store.count("emotion") == expected


def test_short_ack_keeps_review_and_limits(plugin):
    p = plugin
    c = p.chat_context
    c.kinds["a"] = "private"
    p.store.put("review", {"session_id":"a", "id":"pending-x", "status":"待确认", "action":"cancel", "conflicts":[]})
    for stage in ("Planner", "回复"):
        prompt = c.build("a", text="这样呀", stage=stage)
        assert "pending-x" in prompt and c.recent[0]["mode"] == "精简"
        c.build("a", text="这样呀，然后呢？", stage=stage)
        assert c.recent[0]["mode"] == "均衡"
