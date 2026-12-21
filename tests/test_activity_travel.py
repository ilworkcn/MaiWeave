"""自主安排中的路程、到达后的活动与后续念头。"""
from datetime import timedelta

import pytest
from pydantic import ValidationError

from maiweave.core.models import ActivityChoice, PlanPatch, RoutineInput
from test_life_consistency import activity, start
from test_life_scenes import answer as result, memory, outcome
from test_meal_planning import activity as choice, answer, lunch
from test_plugin import plugin


async def test_only_the_journey_home(lunch):
    p = lunch
    now = start(p, 13, 17, location="街坊小饭馆")
    p.ctx.llm.generate.return_value = answer(
        kind="leisure", minutes=15, title="在饭馆里歇够了，戴好耳机慢慢走回宿舍，外头飘着小毛毛雨正好散散步透透气",
        groceries="", cost="", travel_title=None)
    await p.living.choose_activity(now)
    trip, = p.store.all("plan")
    assert p.ctx.llm.generate.await_count == 1
    assert trip["kind"] == "travel" and "戴好耳机" in trip["title"]
    assert p.engine.time(trip["end"]) == now + timedelta(minutes=9)
    p.engine.advance(now + timedelta(minutes=9))
    assert p.engine.state()["location"] == "住处"
    assert not p.engine.current(now + timedelta(minutes=9))
    assert not p.store.all("payment") and not p.store.all("activity_memory")


async def test_arrive_then_eat_and_no_phantom_return(lunch):
    p = lunch
    now = start(p, 18, 10)
    p.spatial.save_route("home", "street", 4, "公交", 2)
    balance = p.engine.wallet.account()["balance"]
    p.ctx.llm.generate.return_value = answer(
        title="刚歇了二十多分钟，干脆披上厚外套去街坊小饭馆点一碗热乎乎的砂锅粉当晚饭暖暖胃，吃完再回宿舍窝着",
        minutes=45, location="街坊小饭馆", food="外食", cost=18)
    await p.living.choose_activity(now)
    assert p.ctx.llm.generate.await_count == 1
    meal, = [r for r in p.store.all("plan") if r["kind"] == "meal"]
    assert meal["title"] == "点一碗热乎乎的砂锅粉当晚饭暖暖胃"
    trip = p.store.get("plan", meal["travel_id"])
    assert trip["title"] == "披上厚外套去街坊小饭馆"
    assert "砂锅粉" not in trip["motivation"]
    assert trip["end"] == meal["start"] == (now + timedelta(minutes=10)).isoformat()
    end = now + timedelta(minutes=55)
    assert meal["end"] == end.isoformat()
    for minute in [0, 4, 10, 55, 55]:
        p.engine.advance(now + timedelta(minutes=minute))
    assert p.engine.wallet.account()["balance"] == balance - 20
    assert sorted(r["amount"] for r in p.store.all("payment")) == [-18, -2]
    p.ctx.llm.generate.return_value = result(p, **outcome(
        activity="晚饭", subject="砂锅粉", summary="吃了砂锅粉，吃完再回宿舍窝着",
        details={"感受": "吃得暖和，饭后走回家"}, next_action="慢慢走回宿舍"))
    await p.continuity.reflect(meal["id"], end)
    record, = p.store.all("activity_memory")
    assert not record["next_action"]
    event = p.store.get("experience", record["experience_id"])
    assert event["summary"] == "吃了砂锅粉" and event["details"]["感受"] == "吃得暖和"
    assert p.engine.state()["location"] == "街坊小饭馆"


@pytest.mark.parametrize("here,title,walk", [
    ("公园", "沿湖散步，听听鸟叫", "沿湖散步，听听鸟叫"),
    ("住处", "去公园散步，听听鸟叫", "散步，听听鸟叫"),
    ("住处", "沿湖散步，听听鸟叫", "沿湖散步，听听鸟叫"),
])
async def test_a_walk_is_an_activity(lunch, here, title, walk):
    p = lunch
    now = start(p, 14, location=here)
    p.ctx.llm.generate.return_value = answer(
        kind="leisure", title=title, minutes=25, location="公园", travel_title="沿着树荫走到公园")
    await p.living.choose_activity(now)
    p.spatial.reconcile(now)
    plan, = [r for r in p.store.all("plan") if r["kind"] == "leisure"]
    assert plan["title"] == walk
    assert p.engine.time(plan["end"]) - p.engine.time(plan["start"]) == timedelta(minutes=25)
    if here == "公园":
        assert len(p.store.all("plan")) == 1 and plan["start"] == now.isoformat()
    else:
        trip = p.store.get("plan", plan["travel_id"])
        assert trip["title"] == "沿着树荫走到公园" and trip["route"]["minutes"] == 15
    assert not p.store.all("payment")


async def test_retiming_preserves_a_trip_but_rerouting_does_not(lunch):
    p = lunch
    now = start(p, 12)
    title = "踩着落叶走去公园"
    plan = p.spatial.schedule(activity(now + timedelta(hours=1), 20, "leisure", "看鸟", "公园"),
                              "", now, autonomous=True, travel_title=title)
    patch = PlanPatch(start=(now + timedelta(hours=2)).isoformat(), end=(now + timedelta(minutes=140)).isoformat())
    plan = p.spatial.change(plan["id"], patch, "", now)
    assert p.store.get("plan", plan["travel_id"])["title"] == title
    p.spatial.save_route("home", "park", 7, "公交", 3)
    p.spatial.reconcile(now)
    trip = p.store.get("plan", plan["travel_id"])
    assert trip["title"] == "前往公园" and "公交" in trip["motivation"]
    assert p.engine.time(trip["start"]) == now + timedelta(minutes=113)
    plan = p.spatial.change(plan["id"], PlanPatch(location="图书馆"), "", now)
    new = p.store.get("plan", plan["travel_id"])
    assert new["title"] == "前往图书馆" and new["end"] == plan["start"]
    assert p.store.get("plan", trip["id"])["status"] == "cancelled"
    assert not p.store.all("payment")


@pytest.mark.parametrize("kind,pay", [("work", 24), ("study", 0)])
async def test_regular_commutes_use_the_real_destination(lunch, kind, pay):
    p = lunch
    now = start(p, 8, 0)
    p.spatial.save_route("home", "library", 12, "公交", 3)
    day = now.date().isoformat()
    p.rhythm.save(RoutineInput(title="图书馆值班" if pay else "图书馆研习课", kind=kind, pay=pay,
                               location="图书馆", start_time="09:00", duration_minutes=60,
                               anchor_date=day, weekdays=[now.weekday()], until=day), "", now)
    for _ in range(2):
        p.rhythm.materialize(now)
        p.spatial.reconcile(now)
    trip, shift = sorted(p.store.all("plan"), key=lambda r: r["start"])
    assert trip["title"] == "前往图书馆" and trip["id"] == shift["travel_id"]
    assert p.engine.time(trip["start"]) == now + timedelta(minutes=48)
    assert trip["end"] == shift["start"]
    for minute in [48, 60, 120, 120]:
        p.engine.advance(now + timedelta(minutes=minute))
    assert sorted(r["amount"] for r in p.store.all("payment")) == ([-3, 24] if pay else [-3])
    assert p.engine.state()["location"] == "图书馆"


async def test_old_journeys_do_not_displace_real_intentions(lunch):
    p = lunch
    now = start(p, 14)
    for key, action in [("a", "走回宿舍"), ("b", "前往图书馆"), ("c", "去公园散步"), ("d", "回家给盆栽浇水")]:
        memory(p, key, now, next_action=action)
    assert {m["id"] for m in p.continuity.open_continuations(now)} == {"c", "d"}
    assert p.store.get("activity_memory", "a")["next_action"] == "走回宿舍"


async def test_pure_journey_replans_before_departure(lunch):
    p = lunch
    now = start(p, 13, 17, location="街坊小饭馆")
    p.ctx.llm.generate.return_value = answer(kind="rest", title="慢慢走回宿舍", minutes=15)
    await p.living.choose_activity(now)
    p.spatial.save_route("街坊小饭馆", "home", 5, "公交", 2)
    p.spatial.reconcile(now)
    trip, = p.store.all("plan")
    assert trip["title"] == "前往住处" and "公交" in trip["motivation"]
    assert p.engine.time(trip["end"]) == now + timedelta(minutes=5)
    for minute in [0, 5, 9]:
        p.engine.advance(now + timedelta(minutes=minute))
    assert [r["amount"] for r in p.store.all("payment")] == [-2]
    assert p.engine.state()["location"] == "住处"


async def test_affordable_walk_does_not_claim_to_ride_a_bus(lunch):
    p = lunch
    now = start(p, 14)
    p.spatial.save_route("home", "park", 5, "公交", 3)
    p.engine.wallet.set_opening(0)
    p.ctx.llm.generate.return_value = answer(kind="leisure", title="湖边听鸟鸣", location="公园",
                                             travel_title="坐公交去公园")
    await p.living.choose_activity(now)
    trip, = [r for r in p.store.all("plan") if r["kind"] == "travel"]
    assert trip["title"] == "前往公园" and trip["route"]["minutes"] == 15
    p.engine.advance(now + timedelta(minutes=15))
    assert not p.store.all("payment") and p.engine.state()["location"] == "公园"


@pytest.mark.parametrize("food", ["热汤面", "外出就餐"])
async def test_priced_dish_uses_the_existing_meal_rule(lunch, food):
    p = lunch
    now = start(p, 18, 10)
    p.ctx.llm.generate.return_value = answer(
        title="点一碗热汤面", location="街坊小饭馆", food=food, cost="16", groceries="",
        travel_title="无")
    await p.living.choose_activity(now)
    trip, meal = sorted(p.store.all("plan"), key=lambda r: r["start"])
    assert trip["title"] == "前往街坊小饭馆"
    assert p.ctx.llm.generate.await_count == 1 and meal["food"] == "外食"
    p.engine.advance(p.engine.time(meal["end"]))
    assert [r["amount"] for r in p.store.all("payment")] == [-16]


def test_do_not_guess_groceries_or_override_explicit_food():
    for extra in [{"groceries": 2, "cost": 15}, {"cost": "0"}, {"cost": 0}, {"cost": -1}]:
        with pytest.raises(ValidationError):
            ActivityChoice(**choice(food="热汤面", **extra))
    assert ActivityChoice(**choice(food="吃留餐", cost=15)).food == "吃留餐"


async def test_on_the_way_fare_and_arrival_are_already_fixed(lunch):
    p = lunch
    now = start(p, 14)
    p.spatial.save_route("home", "park", 9, "公交", 3)
    p.ctx.llm.generate.return_value = answer(kind="leisure", title="沿湖散步", location="公园",
                                             travel_title="坐公交去公园")
    await p.living.choose_activity(now)
    mid = now + timedelta(minutes=3)
    p.engine.advance(mid)
    p.spatial.save_route("home", "park", 15, "步行", 0)
    p.spatial.reconcile(mid)
    p.spatial.reconcile(mid)
    trip, walk = sorted(p.store.all("plan"), key=lambda r: r["start"])
    assert trip["title"] == "坐公交去公园" and trip["route"]["minutes"] == 9
    assert trip["end"] == walk["start"] == (now + timedelta(minutes=9)).isoformat()
    p.engine.advance(p.engine.time(walk["end"]))
    assert [r["amount"] for r in p.store.all("payment")] == [-3]


async def test_park_walk_leaves_the_commute_from_the_park(lunch):
    p = lunch
    now = start(p, 8)
    p.spatial.schedule(activity(now + timedelta(hours=1), 60, "work", "值班", "图书馆"), "", now)
    p.ctx.llm.generate.return_value = answer(kind="leisure", location="公园", title="沿湖散步",
                                             minutes=50, travel_title="趁早晨凉快走去公园")
    await p.living.choose_activity(now)
    p.spatial.reconcile(now)
    journey, walk, commute, work = sorted(p.store.plans_in("scheduled"), key=lambda r: r["start"])
    assert journey["end"] == walk["start"] == (now + timedelta(minutes=15)).isoformat()
    assert walk["end"] == commute["start"] == (now + timedelta(minutes=50)).isoformat()
    assert commute["title"] == "前往图书馆" and commute["route"]["origin"] == "公园"
    assert commute["end"] == work["start"] == (now + timedelta(hours=1)).isoformat()
    p.engine.advance(now + timedelta(minutes=61))
    assert p.engine.state()["location"] == "图书馆"
    assert not p.store.all("payment")


async def test_trip_label_does_not_copy_the_activity(lunch):
    p = lunch
    now = start(p, 13, 0)
    p.ctx.llm.generate.return_value = answer(
        title="去公园沿湖散步", kind="leisure", location="公园", travel_title="去公园沿湖散步")
    await p.living.choose_activity(now)
    trip, walk = sorted(p.store.all("plan"), key=lambda r: r["start"])
    assert "散步" not in trip["title"] and walk["title"] == "沿湖散步"


async def test_park_and_trip_home_in_one_intention_keep_the_walk(lunch):
    p = lunch
    now = start(p, 16)
    memory(p, "loop", now, next_action="沿河散步，走回宿舍")
    assert [r["id"] for r in p.continuity.open_continuations(now)] == ["loop"]
