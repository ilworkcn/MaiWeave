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
