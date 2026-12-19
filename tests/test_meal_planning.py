"""自主活动的餐食字段、重试和饥饿时的实际结算。"""
import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from maiweave.core.models import ActivityChoice, PlanInput
from test_plugin import plugin


def activity(**fields):
    return {"title": "点一碗汤面", "kind": "meal", "location": "住处", "minutes": 20,
            "motivation": "午休吃点东西", **fields}


def answer(**fields):
    return {"success": True, "response": json.dumps(activity(**fields), ensure_ascii=False)}


@pytest.fixture
async def lunch(plugin, monkeypatch):
    p = plugin
    p.worker.cancel()
    await asyncio.gather(p.worker, return_exceptions=True)
    monkeypatch.setattr("maiweave.integrations.usage.asyncio.sleep", AsyncMock())
    now = p.now().replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=1)
    p.now = lambda: now
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "location": "住处", "hunger": 75, "energy": 80,
                              "updated_at": now.isoformat()})
        p.store.put("runtime", {"id": "pantry", "raw": 0, "ready": 0})
    p.ctx.llm.generate.reset_mock()
    p.ctx.llm.generate.return_value = answer(food="现做现吃")
    return p


@pytest.mark.parametrize("groceries,food", [("", "无"), (None, None), (" 无 ", "外食"), ("0", "无关")])
def test_non_food_placeholders_do_not_block_other_activities(groceries, food):
    item = ActivityChoice(**activity(title="整理书桌", kind="leisure", groceries=groceries, food=food))
    assert (item.groceries, item.food) == (0, "")


@pytest.mark.parametrize("fields", [{"food": "汤面"}, {"groceries": -1}, {"groceries": "青菜和肉"},
                                    {"groceries": True}, {"cost": -1}])
def test_real_meal_errors_still_need_correction(fields):
    with pytest.raises(ValidationError):
        ActivityChoice(**activity(**fields))


async def test_buy_groceries_is_not_eating(lunch):
    p = lunch
    p.ctx.llm.generate.return_value = answer(kind="leisure", location="楼下便利店", title="买菜",
                                             food="无", groceries="2餐", cost=18)
    before = p.engine.wallet.account()["balance"]
    await p.plan_life(p.now())
    assert p.ctx.llm.generate.await_count == 1
    buy, = [r for r in p.store.all("plan") if r["kind"] == "leisure"]
    assert buy["groceries"] == 2 and not buy["food"]
    p.engine.advance(p.engine.time(buy["end"]))
    assert p.engine.wallet.pantry()["raw"] == 2
    assert p.engine.wallet.account()["balance"] == before - 18
    assert p.engine.state()["hunger"] >= 75


async def test_activity_usage_and_correction_distinguish_format_from_inventory(lunch):
    p = lunch
    p.ctx.llm.generate.side_effect = [answer(groceries="面条", food="汤面"),
                                      answer(food="现做现吃"), answer(food="外食", cost=16)]
    await p.plan_life(p.now())
    first, second, third = [call.args[0] for call in p.ctx.llm.generate.await_args_list]
    assert '"food":"外食"' in first and '"groceries":' in first
    assert '"food":"现做现吃"' not in first and '"food":"吃留餐"' not in first
    correction = second[len(first):]
    assert "groceries" in correction and "整数" in correction and "food" in correction
    assert "Input should" not in correction
    assert "食材已用完" in third[len(first):]
    report = await p.ui_usage(feature="自主活动")
    assert {r["status"] for r in report["recent"]} == {"结果解析失败", "活动条件不符", "成功"}
    assert report["totals"]["calls"] == 3
    meal, = p.store.all("plan")
    assert (meal["food"], meal["cost"]) == ("外食", 16)


@pytest.mark.parametrize("fields", [{}, {"food": "外食"}, {"kind": "cook", "food": "现做现吃"}])
async def test_missing_price_or_mismatched_food_replans_without_using_raw(lunch, fields):
    p = lunch
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 0})
    p.ctx.llm.generate.side_effect = [answer(**fields), answer(cost=18)]
    await p.plan_life(p.now())
    first, retry = [call.args[0] for call in p.ctx.llm.generate.await_args_list]
    assert "cost" in retry[len(first):] and "food" in retry[len(first):]
    meal, = p.store.all("plan")
    assert meal["food"] == "外食" and meal["cost"] == 18
    p.engine.advance(p.engine.time(meal["end"]))
    assert p.engine.wallet.pantry()["raw"] == 1


@pytest.mark.parametrize("raw,ready,food", [(1, 1, "吃留餐"), (1, 0, "现做现吃"), (0, 0, "外食")])
async def test_hungry_after_three_bad_results_settles_one_meal(lunch, raw, ready, food):
    p = lunch
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": raw, "ready": ready})
    p.ctx.llm.generate.return_value = answer(kind="cook", food="外食")
    w = p.engine.wallet
    before = w.account()["balance"]
    await p.plan_life(p.now())
    await p.plan_life(p.now() + timedelta(minutes=1))
    assert p.ctx.llm.generate.await_count == 3
    meal, = p.store.all("plan")
    assert meal["food"] == food and "简餐" in meal["decision"]["source"]
    assert bool(meal["cost"]) == (food == "外食")
    assert w.account()["balance"] == before and w.pantry()["ready"] == ready
    assert (await p.ui_usage(feature="自主活动"))["totals"]["success_rate"] == 0
    for _ in range(2):
        p.engine.advance(p.engine.time(meal["end"]))
    assert w.pantry()["raw"] == raw - int(food == "现做现吃")
    assert w.pantry()["ready"] == ready - int(food == "吃留餐")
    assert w.account()["balance"] == before - meal["cost"]
    assert p.store.count("payment") == int(food == "外食")
    assert p.engine.state()["hunger"] < 65


async def test_fallback_keeps_shift_and_does_not_eat_home_food_at_work(lunch):
    p, now = lunch, lunch.now()
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 0, "ready": 1})
        p.store.put("state", {**p.engine.state(), "location": "图书馆"})
    job = p.spatial.schedule(PlanInput(title="值班", kind="work", location="图书馆",
                              start=(now + timedelta(minutes=12)).isoformat(),
                              end=(now + timedelta(hours=3)).isoformat()), "", now)
    await p.plan_life(now)
    meal, = [r for r in p.store.all("plan") if r["kind"] == "meal"]
    assert meal["food"] == "外食" and meal["location"] == "图书馆" and meal["end"] <= job["start"]
    p.engine.advance(now + timedelta(minutes=13))
    assert p.engine.wallet.pantry()["ready"] == 1
    assert p.store.get("plan", job["id"])["status"] == "active"


async def test_fallback_reserves_fare_and_never_invents_free_food(lunch):
    p, now = lunch, lunch.now()
    p.engine.wallet.set_opening(8)
    site = p.spatial.save_place("远处仓库", False, "仓库")
    p.spatial.save_route("home", site["id"], 10, "公交", 8)
    job = p.spatial.schedule(PlanInput(title="值班", kind="work", location=site["name"],
                              start=(now + timedelta(minutes=30)).isoformat(),
                              end=(now + timedelta(hours=3)).isoformat()), "", now)
    await p.plan_life(now)
    assert not any(r["kind"] == "meal" for r in p.store.all("plan"))
    assert p.engine.wallet.account()["balance"] == 8
    p.engine.advance(now + timedelta(minutes=31))
    assert p.store.get("plan", job["id"])["status"] == "active"
    assert p.engine.wallet.account()["balance"] == 0


async def test_empty_pantry_and_empty_wallet_does_not_invent_a_meal(lunch):
    p = lunch
    p.engine.wallet.set_opening(0)
    await p.plan_life(p.now())
    assert "用餐" in p.planning_status
    assert p.store.all("plan") == [] and p.store.all("payment") == []
    assert p.engine.state()["hunger"] == 75


async def test_normal_hunger_does_not_trigger_a_fallback(lunch):
    p = lunch
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "hunger": 30})
    with pytest.raises(ValueError, match="食材已用完"):
        await p.living.choose_activity(p.now())
    assert not p.store.all("plan")


async def test_changed_stock_becomes_available_while_retrying(lunch):
    p = lunch

    async def reply(*args, **kwargs):
        if p.ctx.llm.generate.await_count == 3:
            with p.store.db:
                p.store.put("runtime", {"id": "pantry", "raw": 0, "ready": 1})
        return answer(food="现做现吃")

    p.ctx.llm.generate.side_effect = reply
    await p.plan_life(p.now())
    meal, = p.store.all("plan")
    assert meal["food"] == "吃留餐" and meal["cost"] == 0


async def test_shift_added_during_retry_does_not_get_a_shortened_meal(lunch):
    p, now = lunch, lunch.now()

    async def reply(*args, **kwargs):
        if p.ctx.llm.generate.await_count == 2:
            p.engine.create_plan(PlanInput(title="临时值班", kind="work", location="住处",
                                 start=(now + timedelta(minutes=6)).isoformat(),
                                 end=(now + timedelta(hours=1)).isoformat()), "", now)
        return answer(food="现做现吃")

    p.ctx.llm.generate.side_effect = reply
    await p.plan_life(now)
    assert "暂缓用餐" in p.planning_status
    job, = p.store.all("plan")
    assert job["title"] == "临时值班" and not p.store.all("payment")


async def test_meal_fallback_respects_chat_agreements(lunch):
    p, now = lunch, lunch.now()
    with p.store.db:
        p.store.put("chat_arrangement", {"id": "after", "type": "chat_schedule", "title": "稍后一起吃饭",
                    "starts_at": now.isoformat(), "expires_at": (now + timedelta(minutes=40)).isoformat(),
                    "status": "active", "blocked_kinds": ["meal"]})
    await p.plan_life(now)
    assert "稍后一起吃饭" in p.planning_status and not p.store.all("plan")


async def test_reachable_leftover_includes_real_travel(lunch):
    p, now = lunch, lunch.now()
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 0, "ready": 1})
        p.store.put("state", {**p.engine.state(), "location": "公园"})
    p.engine.wallet.set_opening(0)
    await p.plan_life(now)
    meal, = [r for r in p.store.all("plan") if r["kind"] == "meal"]
    trip = p.store.get("plan", meal["travel_id"])
    assert trip["start"] == now.isoformat() and trip["end"] == meal["start"]
    assert meal["location"] == "住处" and meal["food"] == "吃留餐"
    p.engine.advance(p.engine.time(meal["end"]))
    assert p.engine.wallet.pantry()["ready"] == 0 and not p.store.all("payment")


async def test_activity_api_failure_remains_a_service_error(lunch):
    p = lunch
    p.ctx.llm.generate.return_value = {"success": False, "error": "模型不可用"}
    with pytest.raises(RuntimeError, match="模型不可用"):
        await p.plan_life(p.now())
    assert not p.store.all("plan")
    assert {r["status"] for r in (await p.ui_usage(feature="自主活动"))["recent"]} == {"失败"}


async def test_home_meal_and_unpriced_delivery_are_not_interchangeable(lunch):
    p = lunch
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 1})
    p.ctx.llm.generate.side_effect = [answer(title="冰箱里的菜明天再用，现在点份外卖"),
                                      answer(title="热一下冰箱里的饭，吃午饭", food="吃留餐")]
    await p.plan_life(p.now())
    assert p.ctx.llm.generate.await_count == 2
    meal, = p.store.all("plan")
    p.engine.advance(p.engine.time(meal["end"]))
    assert p.engine.wallet.pantry() == {"id": "pantry", "raw": 1, "ready": 0}


@pytest.mark.parametrize("last_valid", [True, False])
@pytest.mark.parametrize("until_shift", [11, 14])
async def test_elapsed_retry_time_is_not_part_of_the_meal(lunch, last_valid, until_shift):
    p, now = lunch, lunch.now()
    shift = now + timedelta(minutes=until_shift)
    p.engine.create_plan(PlanInput(title="值班", kind="work", location="住处", start=shift.isoformat(),
                                  end=(shift + timedelta(hours=2)).isoformat()), "", now)
    after_retry = now + timedelta(minutes=3)

    async def reply(*args, **kwargs):
        if p.ctx.llm.generate.await_count == 3:
            p.engine.advance(after_retry)
            if last_valid:
                return answer(food="外食", cost=16)
        return answer(food="现做现吃")

    p.ctx.llm.generate.side_effect = reply
    await p.plan_life(now)
    meals = [r for r in p.store.all("plan") if r["kind"] == "meal"]
    if until_shift == 11:
        assert not meals
    else:
        meal, = meals
        assert meal["start"] == after_retry.isoformat() and meal["end"] == shift.isoformat()
    p.engine.advance(shift + timedelta(minutes=1))
    assert p.store.count("payment") == len(meals)
    assert p.engine.current(shift)["kind"] == "work"
