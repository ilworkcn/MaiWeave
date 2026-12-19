"""睡前聊天、分段回执与夜间实际睡眠时长。"""
from datetime import timedelta

import pytest

from test_plugin import plugin
from test_greetings import prepare


def setup_night(p):
    p.config.life.autonomous = True
    p.config.life.sleep_hour = 0
    p.config.life.wake_hour = 7
    night = (p.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    p.now = lambda: night
    p.store.put("state", {**p.engine.state(), "location": "住处", "updated_at": night.isoformat(), "sleep_debt": 8})
    return night


def reply():
    return [{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "call_id": "reply-1"}}]


async def test_midnight_delivery_and_sleep_debt(plugin):
    p = plugin
    night = setup_night(p)
    p.store.put("state", {**p.engine.state(), "sleep_debt": 0, "cycle_seconds": 17 * 3600})
    g = p.living.greetings
    g.received("a", "想找人聊聊", night + timedelta(seconds=26))
    assert "聊天" in await p.living.choose_activity(night + timedelta(seconds=27))
    assert not p.store.find("runtime", "planning")
    p.now = lambda: night + timedelta(seconds=51)
    assert await p.sleep_before_send({"session_id": "a"}) == {"action": "continue"}
    at = night + timedelta(minutes=10)
    p.engine.advance(at)
    await p.living.choose_activity(at)
    assert p.living.sleeping(at)
    morning = night + timedelta(hours=7)
    assert p.engine.time(p.engine.current(at)["end"]) == morning
    assert p.engine.advance(morning)["sleep_debt"] == pytest.approx(10 / 60, abs=.002)


@pytest.mark.parametrize("elapsed,minutes", [(0, 10), (60, 5), (120, 1), (180, 1)])
async def test_decay(plugin, elapsed, minutes):
    at = setup_night(plugin) + timedelta(minutes=elapsed)
    g = plugin.living.greetings
    g.received("a", "还有件事", at - timedelta(minutes=minutes))
    assert not g.active(at)
    g.received("a", "还有件事", at - timedelta(minutes=minutes) + timedelta(seconds=1))
    assert g.active(at) == "a"


async def test_group_needs_reply_and_segments_wait_for_record(plugin):
    p = plugin
    night = setup_night(p)
    g = p.living.greetings
    await p.management_message({"session_id":"g", "platform":"qq", "processed_plain_text":"大家好",
                                "message_info":{"group_info":{"group_id":"g"}, "user_info":{"user_id":"u"}}})
    assert not g.active(night)
    g.planned("g", reply(), night, True)
    assert await g.defer_sleep(night)
    g.sent("g", "蓝色", night)
    assert g.active(night) == "g"
    g.sent("g", "晚安", night)
    assert await g.defer_sleep(night)
    p.ctx.db.get.return_value = {"tool_name":"reply"}
    assert not await g.defer_sleep(night)
    g.sent("g", "新分享", night)
    assert not g.active(night)


async def test_private_goodnight_finish_after_receipt(plugin):
    p = plugin
    at = setup_night(p)
    g = p.living.greetings
    g.received("a", "晚安", at)
    g.planned("a", reply(), at, False)
    g.sent("a", "晚安", at)
    assert await g.defer_sleep(at)
    p.ctx.db.get.return_value = {"tool_name":"reply"}
    assert not await g.defer_sleep(at)
    assert not p.ctx.maisaka.proactive.trigger.called


async def test_one_deferred_greeting(plugin):
    p = plugin
    at = (await prepare(p)).replace(hour=23, minute=0)
    p.config.proactive.mode = "自然交流"
    g = p.living.greetings
    g.received("a", "今天真开心", at)
    assert await g.defer_sleep(at)
    later = at + timedelta(minutes=10)
    assert await g.defer_sleep(later)
    assert await g.defer_sleep(later + timedelta(minutes=1))
    assert not await g.defer_sleep(later + timedelta(minutes=3))
    p.ctx.maisaka.proactive.trigger.assert_awaited_once()
    assert p.store.all("share_receipt")[0]["greeting_kind"] == "晚安"


async def test_defer_switches(plugin):
    p = plugin
    at = setup_night(p)
    for switch in ("sleep_defer_enabled", "schedule_enabled", "autonomous"):
        setattr(p.config.life, switch, False)
        p.living.greetings.received("a", "你好", at)
        assert not await p.living.greetings.defer_sleep(at)
        setattr(p.config.life, switch, True)


async def test_chat_on_the_way_home(plugin):
    p = plugin
    night = setup_night(p)
    p.store.put("state", {**p.engine.state(), "location":"公园"})
    await p.living.choose_activity(night)
    at = night + timedelta(minutes=14)
    p.engine.advance(at)
    p.living.greetings.received("a", "猜猜看", at)
    at += timedelta(minutes=2)
    p.living.apply_schedule(at)
    assert p.engine.state()["location"] == "住处"
    assert "聊天" in await p.living.choose_activity(at)
    assert not p.living.sleeping(at)
    at += timedelta(minutes=10)
    p.living.apply_schedule(at)
    await p.living.choose_activity(at)
    assert p.living.sleeping(at)


async def test_multiple_chats_and_new_message_during_reply(plugin):
    p = plugin
    now = setup_night(p)
    g = p.living.greetings
    g.received("other", "先等等", now)
    g.received("a", "晚安", now)
    g.planned("a", reply(), now, False)
    g.received("a", "还有一件事", now + timedelta(seconds=1))
    g.sent("a", "晚安", now + timedelta(seconds=2))
    p.ctx.db.get.return_value = {"tool_name":"reply"}
    assert await g.defer_sleep(now + timedelta(seconds=3))
    assert g.active(now + timedelta(seconds=3)) == "a"


async def test_late_reply_expires(plugin):
    p = plugin
    at = setup_night(p) + timedelta(hours=3)
    g = p.living.greetings
    g.received("a", "蓝色怎么样", at)
    g.planned("a", reply(), at, False)
    assert await g.defer_sleep(at + timedelta(seconds=100))
    assert not await g.defer_sleep(at + timedelta(minutes=3))


async def test_last_message_after_bedtime_between_checks(plugin):
    at = (await prepare(plugin)).replace(hour=23, minute=0)
    plugin.config.proactive.mode = "自然交流"
    g = plugin.living.greetings
    g.received("a", "今天真开心", at)
    assert await g.defer_sleep(at)
    g.received("a", "我也这么觉得", at + timedelta(minutes=1))
    later = at + timedelta(minutes=11)
    assert await g.defer_sleep(later)
    await g.defer_sleep(later + timedelta(seconds=30))
    plugin.ctx.maisaka.proactive.trigger.assert_awaited_once()


async def test_sleep_cycle_nap_offline_and_recovery(plugin):
    p = plugin
    engine = p.engine
    start = engine.time(engine.state()["updated_at"])
    at = lambda hours: start + timedelta(hours=hours)
    assert engine.advance(at(16))["sleep_debt"] == 0
    assert engine.advance(at(24), sleep_windows=[(at(18), at(24))])["sleep_debt"] == 1
    assert engine.advance(at(48), sleep_windows=[(at(30), at(31)), (at(42), at(48))])["sleep_debt"] == 1
    assert engine.advance(at(72), sleep_windows=[(at(64), at(72))])["sleep_debt"] == 0
    assert engine.advance(at(72))["sleep_debt"] == 0


async def test_restore_state_keeps_plans_and_wallet(plugin):
    from maiweave.core.models import PlanInput
    p = plugin
    now = p.now()
    p.now = lambda: now
    p.engine.create_plan(PlanInput(title="读书", start=now.isoformat(), end=(now + timedelta(hours=1)).isoformat()), "", now)
    p.engine.advance(now)
    p.store.put("state", {**p.engine.state(), "sleep_debt": 4, "cycle_seconds": 80000, "energy": 18, "mood": -20})
    wallet = p.engine.wallet.account()
    with pytest.raises(ValueError):
        await p.ui_restore_state("other")
    with p.store.db:
        p.engine.add_effect("好事", "好事", 4, -2, now, 24)
        p.engine.add_effect("坏事", "坏事", -12, 8, now, 24)
        p.engine.add_effect("将来", "将来", 5, -3, now + timedelta(hours=2), 24)
    await p.ui_restore_state("sleep")
    assert all(p.store.get("effect", k)["status"] == "active" for k in ("好事", "坏事"))
    state = p.engine.state()
    assert state["sleep_debt"] == state["cycle_seconds"] == state["sleep_seconds"] == 0
    assert state["energy"] == 18 and state["mood"] == -20
    await p.ui_restore_state("all")
    assert all(p.store.get("effect", k)["status"] == "resolved" for k in ("好事", "坏事"))
    state = (await p.ui_dashboard())["state"]
    assert [state[k] for k in ("energy", "hunger", "stress", "mood")] == [100, 20, 0, 0]
    assert p.engine.wallet.account() == wallet
    assert p.engine.current(now)["title"] == "读书"
    assert p.store.get("effect", "将来")["status"] == "active"
    later = p.engine.advance(now + timedelta(hours=1))
    # 旧影响结束，阅读一小时只计算这一小时的放松。
    assert (later["energy"], later["mood"], later["stress"]) == (97, 1.44, 0)
