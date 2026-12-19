"""跨日、跨地点和替换活动后，核对实际留下的安排、收支与生活记录。"""
from datetime import timedelta

import pytest

from maiweave.core.models import Occupation, PlanInput, PlanPromise, WeeklyDuty
from maiweave.life.scenes import local_detail
from test_meal_planning import answer, lunch
from test_plugin import plugin


def start(p, hour=12, minute=0, day=18, **state):
    now = p.now().replace(year=2026, month=12, day=day, hour=hour, minute=minute)
    p.now = lambda: now
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "updated_at": now.isoformat(), "hunger": 40,
                              "sleep_debt": 0, "mood": 0, **state})
    return now


def activity(now, minutes, kind, title, place="住处", **fields):
    return PlanInput(title=title, kind=kind, location=place, start=now.isoformat(),
                     end=(now + timedelta(minutes=minutes)).isoformat(), **fields)


def bus_stop(p):
    site = p.spatial.save_place("河西市集", True, "离家较远")
    p.spatial.save_route("home", site["id"], 10, "公交", 8)
    return site["name"]


@pytest.mark.parametrize("budget,away", [(24, False), (32, True)])
async def test_late_meal_leaves_a_way_home_and_actual_sleep(lunch, budget, away):
    p = lunch
    now = start(p, 22, 20, hunger=55)
    p.config.life.schedule_enabled = True
    p.engine.wallet.set_opening(budget)
    site = bus_stop(p)
    p.ctx.llm.generate.return_value = answer(location=site, minutes=15, food="外食", cost=16)
    await p.living.choose_activity(now)
    meal, = [r for r in p.store.all("plan") if r["kind"] == "meal"]
    assert (meal["location"] == site) == away
    for minute in [25, 30, 40, 519]:
        at = now + timedelta(minutes=minute)
        p.engine.advance(at)
        p.spatial.reconcile(at)
        await p.living.choose_activity(at)
    sleep = p.engine.current(at)
    assert sleep["kind"] == "sleep" and sleep["elapsed_seconds"] == 479 * 60
    assert p.engine.state()["location"] == "住处"
    assert p.engine.wallet.account()["balance"] == (0 if away else 9)
    assert [r["kind"] for r in p.store.all("plan")].count("meal") == 1


@pytest.mark.parametrize("bad_choice", [False, True])
async def test_lunch_and_fallback_reserve_the_same_commute(lunch, bad_choice):
    p, now = lunch, lunch.now()
    p.engine.wallet.set_opening(20)
    job = p.spatial.schedule(activity(now + timedelta(minutes=40), 120, "work", "值班", bus_stop(p)), "", now)
    if not bad_choice:
        p.ctx.llm.generate.return_value = answer(food="外食", cost=16)
    await p.living.choose_activity(now)
    assert p.engine.current(now)["cost"] == 8
    for minute in (20, 30, 40):
        at = now + timedelta(minutes=minute)
        p.engine.advance(at)
        p.spatial.reconcile(at)
    assert p.engine.state()["location"] == job["location"]
    assert p.store.get("plan", job["id"])["status"] == "active"
    assert p.engine.wallet.account()["balance"] == 4


async def test_evening_walk_uses_actual_remaining_budget(lunch):
    p = lunch
    now = start(p, 22, 10, hunger=57)
    p.config.life.schedule_enabled = True
    p.engine.wallet.set_opening(24)
    site = bus_stop(p)
    p.spatial.save_route("street", p.spatial.place(site)["id"], 17, "步行", 0)
    p.ctx.llm.generate.return_value = answer(location=site, minutes=15, food="外食", cost=16)
    await p.living.choose_activity(now)
    end = now + timedelta(minutes=25)
    p.engine.advance(end)
    await p.living.choose_activity(end)
    trip = p.engine.current(end)
    assert trip["route"]["minutes"] == 20
    assert all(r["mode"] == "步行" and not r.get("fare", 0) for r in trip["route"]["legs"])
    bedtime = now + timedelta(minutes=50)
    p.engine.advance(bedtime)
    await p.living.choose_activity(bedtime)
    assert p.engine.current(bedtime)["kind"] == "sleep" and p.engine.state()["location"] == "住处"
    assert p.engine.wallet.account()["balance"] == 0


async def test_must_reserve_commute_when_buying_groceries(lunch):
    p = lunch
    now = start(p)
    p.engine.wallet.set_opening(20)
    p.spatial.schedule(activity(now + timedelta(minutes=40), 120, "work", "上班", bus_stop(p)), "", now)
    p.ctx.llm.generate.return_value = answer(kind="leisure", title="买米面蔬菜", groceries=3, cost=16)
    assert "还差4" in await p.living.choose_activity(now)
    assert p.engine.wallet.pantry()["raw"] == 0 and not p.store.all("payment")


@pytest.mark.parametrize("pay,owed,price", [(5, 0, 8), (8, 0, 12), (18, 13, 8)])
async def test_return_fare_only_uses_wages_left_after_repayment(lunch, pay, owed, price):
    p, now = lunch, lunch.now()
    p.config.life.schedule_enabled = True
    wallet = p.engine.wallet
    wallet.set_opening(20 - owed)
    if owed:
        wallet.need("书钱", 20, "private", now)
        request, = p.store.all("money_request")
        wallet.notice(request, "private", "u")
        assert wallet.respond(request["id"], "private", "u", "lend", now)["owed"] == owed
    # 中间还有一项在家就能完成的安排，后面的班次仍然要留车费。
    p.engine.create_plan(activity(now + timedelta(minutes=20), 10, "leisure", "收拾自己的包"), "", now)
    job = p.spatial.schedule(activity(now + timedelta(minutes=40), 120, "work", "值班", bus_stop(p)), "", now)
    with p.store.db:
        p.store.put("plan", {**job, "pay": pay})
    p.ctx.llm.generate.return_value = answer(food="外食", cost=12)
    await p.living.choose_activity(now)
    assert p.engine.current(now)["cost"] == price
    p.engine.advance(now + timedelta(minutes=160))
    assert p.engine.wallet.account()["balance"] == 20 - price - 8 + pay - owed
    if owed:
        assert p.store.get("money_request", request["id"])["owed"] == 0
    at = now.replace(hour=22, minute=40)
    p.engine.advance(at)
    await p.living.choose_activity(at)
    p.engine.advance(at + timedelta(minutes=20))
    assert p.engine.state()["location"] == "住处"
    assert p.engine.wallet.account()["balance"] == 20 - price - 16 + pay - owed


@pytest.mark.parametrize("steps", [range(1, 21), [10, 20], [20]])
async def test_month_boundary_reserves_meal_before_bills(lunch, steps):
    p = lunch
    now = start(p, 23, 50, 31, hunger=75)
    w = p.engine.wallet
    w.set_opening(1780)
    w.configure_rent(1600, 1, now, utilities=180)
    p.ctx.llm.generate.return_value = answer(food="外食", cost=16)
    await p.living.choose_activity(now)
    for minute in [*steps, 20, 21]:
        at = now + timedelta(minutes=minute)
        p.engine.advance(at)
        w.refresh(at)
        assert w.account()["balance"] >= 0
    assert w.account()["balance"] == 164
    assert sorted(r["amount"] for r in p.store.all("payment")) == [-1600, -16]
    assert p.store.get("runtime", "utilities")["pending"] == [{"month": "2027-01", "amount": 180}]
    request, = p.store.all("money_request")
    assert request["amount"] == 16


@pytest.mark.parametrize("change,deliver", [
    ("休息", False), ("整理开会材料", False), ("核对旧诗集的引句", True), ("推迟", True), ("取消", False),
])
async def test_completed_promise_is_about_the_original_task(lunch, change, deliver):
    p = lunch
    now = start(p, energy=22 if change == "休息" else 78)
    p.config.proactive.enabled = True
    p.config.proactive.session_ids = ["chat-a"]
    p.config.continuity.adaptive_schedule = True
    value = activity(now + timedelta(minutes=30), 30, "study", "核对旧诗集的引文", flexible=True)
    task = p.spatial.schedule(value, "chat-a", now)
    promise = PlanPromise(plan_id=task["id"], when="completion", action="promise",
                          topic="这句诗出自哪本书", evidence="我核对完就跟你说")
    p.continuity.plan_promise(promise, "chat-a", now)
    if change == "休息":
        p.living.adjust(now)
    elif change == "推迟":
        p.living.adjust(now, "收快递", (now + timedelta(minutes=50)).isoformat())
    elif change == "取消":
        await p.ui_plan_action(task["id"], "cancel")
    else:
        await p.ui_update_plan(task["id"], new_title=change)
    current = p.store.get("plan", task["id"])
    end = p.engine.time(current["end"]) + timedelta(seconds=1)
    p.engine.advance(end)
    p.now = lambda: end
    p.continuity.expire_threads(end)
    thread, = p.store.all("thread")
    assert bool(p.continuity.can_report(thread)) == deliver
    await p.living.share(end)
    assert ("这句诗出自哪本书" in str(p.ctx.maisaka.proactive.trigger.call_args)) == deliver


@pytest.mark.parametrize("title", ["给好友发个微信报平安", "把刚拍的雪景给你发过去，等你看看",
                                   "收到你的消息，告诉你我也舍不得睡"])
async def test_simulated_message_never_becomes_chat_or_diary_evidence(lunch, title):
    p = lunch
    now = start(p)
    p.ctx.llm.generate.side_effect = [answer(kind="social", title=title),
                                      answer(kind="leisure", title="给刚画完的速写拍照留念")]
    await p.living.choose_activity(now)
    end = now + timedelta(minutes=21)
    p.engine.advance(end)
    p.now = lambda: end
    assert p.ctx.send.image.await_count == 0
    material = p.diary.material(now.date(), end)
    assert title not in str(material) and "速写" in str(material["经历"])
    for session in ("a", "chat-a"):
        for stage in ("Planner", "回复"):
            assert title not in str(p.chat_context.build(session, text="刚才做了什么", stage=stage))
    assert local_detail("在门口拍了一张雪景，把照片给你发过去，等你看看") == "在门口拍了一张雪景"


@pytest.mark.parametrize("initial", [0, -25])
@pytest.mark.parametrize("parts", [1, 2, 6, 12])
async def test_same_time_relaxing_has_same_mood_effect(lunch, initial, parts):
    p = lunch
    now = start(p, mood=initial)
    minutes = 120 // parts
    for i in range(parts):
        p.engine.create_plan(activity(now + timedelta(minutes=i * minutes), minutes, "leisure", "听歌"), "", now)
    state = p.engine.advance(now + timedelta(hours=2))
    assert state["mood"] == pytest.approx(24 + (initial - 24) * 0.94 ** 2, abs=0.01)
    assert state["energy"] == 74


@pytest.mark.parametrize("mode", ["整夜", "一小时", "空档", "两次重启", "通宵"])
async def test_morning_matches_sleep_actually_taken(lunch, mode):
    p = lunch
    now = start(p, 23, energy=30, hunger=20)
    p.config.life.schedule_enabled = p.config.proactive.natural_greetings = True
    if mode == "整夜":
        await p.living.choose_activity(now)
    elif mode == "一小时":
        p.engine.create_plan(activity(now, 60, "sleep", "睡觉"), "", now, autonomous=True)
    elif mode == "两次重启":
        p.living.apply_schedule(now + timedelta(hours=6), resuming=True)
    elif mode == "通宵":
        p.engine.create_plan(activity(now, 480, "leisure", "通宵拼图"), "", now)
    end = now + timedelta(hours=8, minutes=5)
    p.now = lambda: end
    p.living.apply_schedule(end, resuming=True)
    p.living.apply_schedule(end, resuming=True)
    greeting = p.living.greetings.window(end)
    if mode == "通宵":
        assert greeting is None and p.engine.state()["sleep_seconds"] == 0
        return
    assert greeting["kind"] == "早安" and p.engine.state()["sleep_seconds"] == 8 * 3600
    assert "洗漱" in await p.living.choose_activity(end)
    after = end + timedelta(minutes=15)
    p.engine.advance(after)
    assert p.living.morning_routine(after, p.store.all("plan"), p.engine.state(), 60) is None


@pytest.mark.parametrize("wake,expect", [(7, False), (16, True)])
async def test_afternoon_nap_or_night_shift_wake(lunch, wake, expect):
    p = lunch
    now = start(p, 13)
    p.config.life.schedule_enabled = p.config.proactive.natural_greetings = True
    if wake == 16:
        p.config.life.sleep_hour, p.config.life.wake_hour = 9, 16
    p.engine.create_plan(activity(now, 180, "sleep", "睡觉"), "", now)
    end = now + timedelta(minutes=185)
    p.engine.advance(end)
    assert bool(p.living.greetings.window(end)) == expect
    assert bool(p.living.morning_routine(end, p.store.all("plan"), p.engine.state(), 60)) == expect


@pytest.mark.parametrize("breakfast", [True, False])
async def test_bring_one_meal_to_work_and_finish_it_once(lunch, breakfast):
    p = lunch
    now = start(p, 19, hunger=15)
    w = p.engine.wallet
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 0})
    p.ctx.llm.generate.return_value = answer(kind="cook", food="做好留餐", title="做一份明天带去店里的便当")
    await p.living.choose_activity(now)
    p.engine.advance(now + timedelta(minutes=20))
    assert w.pantry()["ready"] == 1 and w.pantry()["raw"] == 0
    morning = now + timedelta(hours=12)
    p.engine.create_plan(activity(now + timedelta(hours=4), 480, "sleep", "夜间睡眠"), "", now)
    if breakfast:
        p.engine.create_plan(activity(morning, 15, "meal", "和家人吃早餐"), "", now)
    morning += timedelta(minutes=20)
    p.engine.advance(morning)
    p.now = lambda: morning
    p.ctx.llm.generate.return_value = answer(kind="leisure", title="取上昨晚分装好的便当，装进外带袋")
    await p.living.choose_activity(morning)
    p.engine.advance(morning + timedelta(minutes=20))
    assert w.pantry()["packed"] == 1 and not w.pantry()["ready"]
    assert "明天带去" in w.pantry()["packed_name"]
    job = morning.replace(hour=8, minute=0)
    p.spatial.schedule(activity(job, 240, "work", "上班", bus_stop(p)), "", morning + timedelta(minutes=20))
    noon = job + timedelta(hours=4)
    p.now = lambda: noon
    p.engine.advance(noon)
    hunger = p.engine.state()["hunger"]
    p.ctx.llm.generate.return_value = answer(food="吃留餐", title="在店里热好带来的便当吃掉", location="河西市集")
    await p.living.choose_activity(noon)
    assert p.engine.current(noon)["food"] == "吃便当"
    end = noon + timedelta(minutes=20)
    p.engine.advance(end)
    p.engine.advance(end + timedelta(seconds=1))
    assert p.engine.state()["location"] == "河西市集" and p.engine.state()["hunger"] < hunger
    assert w.pantry() == {"id": "pantry", "raw": 0, "ready": 0}
    assert w.pantry_notes()["ready"] == []
    assert [r["amount"] for r in p.store.all("payment")] == [-8]


@pytest.mark.parametrize("routine", [False, True])
async def test_one_leftover_cannot_cover_two_meals(lunch, routine):
    p = lunch
    now = start(p, 7, 29, hunger=75)
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 0, "ready": 1})
    if routine:
        await p.ui_save_routine(title="吃冰箱留的早餐", anchor_date=now.date().isoformat(), start_time="07:30",
                                duration_minutes=20, frequency="daily", kind="meal", location="住处")
    else:
        for i in range(2):
            value = activity(now + timedelta(days=i, minutes=1), 20, "meal", "吃掉冰箱里最后一份留餐")
            p.engine.create_plan(value, "", now)
    p.engine.advance(now + timedelta(minutes=21))
    assert p.engine.state()["hunger"] < 30 and p.engine.wallet.pantry()["ready"] == 0
    p.engine.advance(now + timedelta(days=1, minutes=21))
    assert p.engine.state()["hunger"] == 100
    meals = [r for r in p.store.all("plan") if r["kind"] == "meal"]
    assert len([m for m in meals if m["status"] == "completed"]) == 1
    assert any(m["status"] == "cancelled" and "留餐" in m["blocking_reason"] for m in meals)


async def test_repeated_preparation_leads_to_a_real_meal(lunch):
    p, now = lunch, lunch.now()
    with p.store.db:
        p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 0})
    p.ctx.llm.generate.return_value = answer(kind="cook", food="备料", title="切好青菜")
    await p.living.choose_activity(now)
    at = now + timedelta(minutes=20)
    p.engine.advance(at)
    assert p.engine.state()["hunger"] > 75
    await p.living.choose_activity(at)
    assert p.engine.current(at)["food"] == "现做现吃"
    p.engine.advance(at + timedelta(minutes=25))
    assert p.engine.state()["hunger"] < 30 and p.engine.wallet.pantry()["raw"] == 0
    # 一小时内继续选同一份菜，空冰箱不能再开饭，也不该把刚才的用餐记成规划失败。
    later = now + timedelta(hours=1)
    p.engine.advance(later)
    assert await p.living.choose_activity(later) == "暂缓备餐，家里食材已用完"
    assert not p.engine.current(later) and not p.store.all("money_request")
    assert sum(r["kind"] == "meal" for r in p.store.all("plan")) == 1


@pytest.mark.parametrize("food", ["受招待", "外食", "现做现吃"])
async def test_empty_fridge_and_wallet_need_help_not_an_invented_free_lunch(lunch, food):
    p, now = lunch, lunch.now()
    p.engine.wallet.set_opening(0)
    p.ctx.llm.generate.return_value = answer(food=food, title="同事请我吃饭", cost=8 if food == "外食" else 0)
    assert "暂缓用餐" in await p.living.choose_activity(now)
    assert not p.engine.current(now)
    request, = p.store.all("money_request")
    assert request["amount"] == 5 and not request["session"]
    assert p.engine.state()["hunger"] == 75


async def test_meal_included_in_shift_is_available(lunch):
    p, now = lunch, lunch.now()
    site = p.spatial.save_place("食堂", False, "工作日提供免费午餐")
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "location": site["name"]})
    p.engine.wallet.set_opening(0)
    p.ctx.llm.generate.return_value = answer(title="吃员工餐", location="食堂", food="受招待")
    await p.living.choose_activity(now)
    assert p.engine.current(now)["food"] == "受招待"
    p.engine.advance(now + timedelta(minutes=20))
    assert p.engine.state()["hunger"] < 30 and not p.store.all("money_request")


@pytest.mark.parametrize("title", ["请我帮忙整理货架", "今天不供餐", "下次请我吃饭"])
async def test_not_a_meal_offer(lunch, title):
    p, now = lunch, lunch.now()
    site = p.spatial.save_place("小店", False, title)
    assert not p.living.meal_offered(site["name"], now, [])


async def test_repeated_imagined_contact_is_not_sent_or_saved(lunch):
    p = lunch
    now = start(p)
    p.ctx.llm.generate.return_value = answer(kind="social", title="把刚拍的雪景给你发过去，等你看看")
    assert "暂缓" in await p.living.choose_activity(now)
    assert not p.store.all("plan") and not p.store.all("experience")
    p.ctx.send.image.assert_not_awaited()


def test_old_promise_needs_the_same_chapter():
    from maiweave.life.continuity import Continuity

    thread = {"title": "完成「核对旧诗集第2章的引文」后报信", "when": "completion"}
    assert not Continuity.same_activity(thread, {"kind": "study", "title": "核对旧诗集第3章的引文"})
    assert Continuity.same_activity(thread, {"kind": "study", "title": "核对旧诗集第 2 章的引文。"})


@pytest.mark.parametrize("day", [18, 19])
async def test_regular_work_stays_inside_the_shift_unless_explicit(lunch, day):
    p = lunch
    now = start(p, 9, day=day)
    p.config.life.work_rest_mode = "周六、周日双休"
    duty = WeeklyDuty(kind="work", title="店内日班", location="花店", weekdays=[0, 1, 2, 3, 4],
                      start_time="10:00", duration_minutes=480)
    p.rhythm.apply_occupation("花店员工", Occupation(name="花店员工", duties=[duty]), {}, now)
    p.rhythm.materialize(now)
    p.ctx.llm.generate.side_effect = [answer(kind="work", title="去花店替班，补齐包装纸", location="花店"),
                                      answer(kind="leisure", title="整理自己的背包")]
    await p.living.choose_activity(now)
    assert p.engine.current(now)["title"] == "整理自己的背包"
    assert all("替班" not in r["title"] for r in p.store.all("plan"))
    if day == 19:
        explicit = activity(now + timedelta(hours=2), 90, "work", "约好的临时换班", "花店")
        assert p.spatial.schedule(explicit, "", now)["status"] == "scheduled"


@pytest.mark.parametrize("already_planned", [True, False])
async def test_missed_lunch_and_booked_dinner(lunch, already_planned):
    p = lunch
    now = start(p, 7, 30, hunger=30, energy=95)
    p.engine.create_plan(activity(now, 30, "meal", "早餐"), "", now)
    for hour in (8, 13):
        p.engine.create_plan(activity(now.replace(hour=hour, minute=0), 240, "work", "上班"), "", now)
    at = now.replace(hour=17, minute=0)
    if already_planned:
        p.engine.create_plan(activity(at + timedelta(minutes=30), 30, "meal", "约好的晚饭"), "", now)
    p.engine.advance(at)
    assert p.engine.state()["hunger"] == 45
    p.now = lambda: at
    p.ctx.llm.generate.return_value = answer(kind="leisure", title="坐下来听会儿歌")
    await p.living.choose_activity(at)
    assert p.engine.current(at)["kind"] == ("leisure" if already_planned else "meal")
    assert p.ctx.llm.generate.await_count == 1
