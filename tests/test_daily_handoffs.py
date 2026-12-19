"""从备餐到出门、做完再分享，核对同一件事的时间和进度。"""
from datetime import timedelta

import pytest

from maiweave.core.engine import LifeEngine
from maiweave.life.scenes import planning_preferences, story_context
from test_activity_connections import set_time
from test_life_consistency import activity, bus_stop
from test_life_scenes import answer, finish, memory, outcome
from test_meal_planning import answer as choice, lunch
from test_plugin import plugin
from test_proactive_modes import prepare


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_sharing_checks_later_result_and_uses_the_work_time(plugin, monkeypatch, mode):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.mode = mode
    monkeypatch.setattr(p, "now", lambda: now)
    with p.store.db:
        old, new = p.store.all("experience")
        p.store.put("experience", {**old, "plan_id": "烤面包", "revision": 2, "importance": 8,
                    "occurred_at": (now - timedelta(hours=1)).isoformat(),
                    "summary": "香草面包出炉了", "share_point": "好奇切开以后是什么味"})
        p.store.put("experience", {**new, "plan_id": "吃面包", "revision": 2, "importance": 1,
                    "summary": "香草面包切开尝了，中间有点咸"})
        for key in ("烤面包", "吃面包"):
            p.store.put("plan", dict(id=key, kind="work", subject="迷迭香草面包", participants=[],
                                     status="completed", session_id="chat-a", title=key,
                                     shift_scene={"done": True, "finished_at": (now - timedelta(hours=3)).isoformat()}))
    await p.living.share(now)
    method = p.ctx.maisaka.proactive.trigger if mode == "自然交流" else p.ctx.maisaka.reply.generate
    intent = method.await_args.args[1]
    assert "中间有点咸" in intent and "约3小时前" in intent and "40字" in intent
    assert p.ctx.llm.generate.await_count == 1
    if mode == "自然交流":
        row, = p.store.session_receipts("chat-a")
        p.living.receipts.turn["chat-a"] = row["id"]
        p.living.receipts.observe("chat-a", [{"item_type": "FunctionCallItem",
            "tool_call": {"func_name": "reply", "call_id": "test"}}])
        p.chat_context.kinds["chat-a"] = "private"
        p.chat_context.proactive_turns.add("chat-a")
        text = p.chat_context.build("chat-a", stage="回复")
        assert "中间有点咸" in text and "约3小时前" in text


@pytest.mark.parametrize("mode", ["主动表达", "自然交流"])
@pytest.mark.parametrize("change", ["旧事", "新经历", "新来信", "到期", "别的聊天"])
async def test_deferral_does_not_rotate_older_candidates(plugin, monkeypatch, mode, change):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.mode = mode
    p.config.proactive.retry_minutes = 60
    p.store.put("share_receipt", {"id": "已推迟", "session": "chat-b" if change == "别的聊天" else "chat-a",
                "outcome": "稍后再聊", "created": now.isoformat(), "record_id": "另一件事",
                "candidate_ids": ["另一件事"], "notice": False})
    if change == "新经历":
        old = p.store.all("experience")[1]
        p.store.put("experience", {**old, "summary": "收到新书的样稿", "occurred_at": (now + timedelta(minutes=5)).isoformat()})
    if change == "新来信":
        p.store.put("runtime", {"id": "chat_schedule:chat-a", "received_at": (now + timedelta(minutes=1)).isoformat()})
    p.ctx.llm.generate.side_effect = None
    p.ctx.llm.generate.return_value = answer(p, send=False, reason="给对方留些空间")
    await p.living.share(now + timedelta(minutes=60 if change == "到期" else 30))
    assert p.ctx.llm.generate.await_count == (0 if change == "旧事" else 1)
    assert not any(r.get("sent_at") for r in p.store.all("share_receipt"))


@pytest.mark.parametrize("hour,expected", [(21, "今天晚上"), (0, "昨天晚上")])
def test_sharing_recalls_the_day_of_the_event(plugin, hour, expected):
    at = plugin.now().replace(hour=20, minute=2)
    now = at.replace(hour=hour, minute=10) + timedelta(days=int(hour == 0))
    event = dict(source="simulated", occurred_at=at.isoformat())
    when, _ = story_context(plugin.engine, event, now, [])
    assert "20:02" in when and expected in when


def test_no_unrelated_or_private_followup(plugin):
    p, now = plugin, plugin.now()
    item = dict(id="甲", session_id="", source="simulated", summary="刚做好兔子挂件", plan_id="作品",
                occurred_at=(now - timedelta(hours=1)).isoformat())
    later = {**item, "id": "乙", "plan_id": "进展", "occurred_at": now.isoformat(), "summary": "兔子挂件装好扣子"}
    p.store.put("plan", {"id": "作品", "subject": "兔子挂件"})
    p.store.put("plan", {"id": "进展", "status": "completed"})
    for patch in ({"session_id": "另一私聊"}, {"details": {"共同经历": "读者"}}, {"source": "observed"},
                  {"summary": "回家收拾书桌"}, {"occurred_at": (now + timedelta(minutes=1)).isoformat()}):
        assert not story_context(p.engine, item, now, [{**later, **patch}])[1]
    assert "装好扣子" in story_context(p.engine, item, now, [later])[1]
    cut = {**later, "summary": "兔子挂件已经挂上书包"}
    later.update(occurred_at=(now - timedelta(minutes=15)).isoformat())
    update = story_context(p.engine, item, now, [cut, later])[1]
    assert update.index("装好扣子") < update.index("挂上书包")


@pytest.mark.parametrize("offline", [False, True])
def test_commute_takes_the_lunchbox_and_only_that_one(plugin, offline):
    p, w = plugin, plugin.engine.wallet
    start = p.now().replace(hour=7, minute=50, second=0, microsecond=0)
    set_time(p, start)
    w.set_opening(100)
    w._apply_food("做好留餐", title="早先留好的晚饭")
    cook = p.engine.create_plan(activity(start, 30, "cook", "做一份便当", motivation="长班轮休吃"), "", start)
    p.store.put("plan", {**cook, "food": "做好留餐"})
    at = start + timedelta(minutes=40)
    job = p.spatial.schedule(activity(at, 480, "work", "理货", bus_stop(p)), "", start)
    p.store.put("plan", {**job, "routine_id": "排班", "pay": 240})
    if not offline:
        p.engine.advance(at - timedelta(minutes=10))
        assert w.pantry()["packed_name"] == "做一份便当" and w.pantry()["raw"] == 1
    for _ in range(2):
        LifeEngine(p.store, p.engine.timezone, start).advance(at + timedelta(hours=8))
    assert p.store.get("plan", job["id"])["shift_meal"]["food"] == "吃便当"
    assert w.pantry() == {"id": "pantry", "raw": 1, "ready": 1}
    assert w.pantry_notes()["ready"] == ["早先留好的晚饭"]
    assert sorted(r["amount"] for r in p.store.all("payment")) == [-8, 240]


@pytest.mark.parametrize("case", ["车费不足", "留给明天", "普通留餐", "已带一份", "其他人的便当"])
def test_do_not_pack_unrelated_meals(plugin, case):
    p, w = plugin, plugin.engine.wallet
    start = p.now().replace(hour=7, minute=0, second=0, microsecond=0)
    set_time(p, start)
    w.set_opening(50)
    title = {"留给明天": "做明天的便当", "普通留餐": "备晚饭", "其他人的便当": "给朋友做便当"}.get(case, "做午饭便当")
    if case == "已带一份":
        w._apply_food("做好留餐", title="自己的午饭")
        w._apply_food("带便当")
    cook = p.engine.create_plan(activity(start, 30, "cook", title), "", start)
    p.store.put("plan", {**cook, "food": "做好留餐"})
    at = start + timedelta(hours=1)
    job = p.spatial.schedule(activity(at, 480, "work", "理货", bus_stop(p)), "", start)
    p.store.put("plan", {**job, "routine_id": "排班"})
    if case == "车费不足":
        w.set_opening(0)
    p.engine.advance(at)
    assert w.pantry()["ready"] == 1
    assert w.pantry().get("packed_name", "") == ("自己的午饭" if case == "已带一份" else "")


async def test_already_eaten_meal_does_not_start_another_meal(plugin):
    p, now = plugin, plugin.now()
    plan, end = finish(p, now, "番茄鸡蛋面", kind="meal")
    p.store.put("plan", {**plan, "food": "现做现吃"})
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity="午餐", subject="面条", summary="吃完了面",
        next_action="接着用餐，吃刚做好的面条。"))
    await p.continuity.reflect(plan["id"], end)
    assert "现做现吃" in p.ctx.llm.generate.await_args.args[0]
    assert not p.store.get("experience", plan["experience_id"])["next_action"]
    memory(p, "旧用餐", end, kind="meal", next_action="接着用餐，吃刚做好的面条。")
    memory(p, "今天", end, kind="meal", next_date=end.date().isoformat(), next_action="继续用餐，吃刚做好的面条")
    memory(p, "下周", end, kind="meal", next_date=(end + timedelta(days=7)).date().isoformat(),
           next_action="继续用餐，参加下一场试吃")
    memory(p, "餐后", end, kind="meal", next_action="饭后收好食谱")
    memory(p, "留餐", end, kind="cook", next_action="接着用餐，吃刚做好的面条。")
    assert {m["id"] for m in p.continuity.open_continuations(end)} == {"餐后", "留餐"}
    assert "下周" in {m["id"] for m in p.continuity.open_continuations(end + timedelta(days=7))}


async def test_no_cooking_without_stock_or_second_meal(lunch):
    p, now = lunch, lunch.now()
    set_time(p, now)
    p.ctx.llm.generate.return_value = choice(kind="cook", title="准备明早的面团", food="")
    assert await p.living.choose_activity(now) == "暂缓备餐，家里食材已用完"
    first = p.ctx.llm.generate.await_args_list[0].args[0]
    assert "/cook" not in first and "meal或cook" not in first and "groceries" in first
    assert not p.store.all("plan") and not p.store.all("payment")


@pytest.mark.parametrize("title", ["用现有食材煮一小碗清淡鸡蛋青菜汤面", "在厨房用鸡蛋、青菜和挂面做蛋饼配清汤面当午饭"])
async def test_explicit_home_ingredients_work_without_a_food_label(lunch, title):
    p, now = lunch, lunch.now()
    p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 0})
    p.ctx.llm.generate.return_value = choice(title=title)
    await p.living.choose_activity(now)
    assert p.ctx.llm.generate.await_count == 1
    assert p.engine.current(now)["food"] == "现做现吃"
    p.engine.advance(now + timedelta(minutes=20))
    assert p.engine.wallet.pantry()["raw"] == 0 and not p.store.all("payment")


@pytest.mark.parametrize("title,location,cost,food", [
    ("在厨房加热留好的香草小餐包当早餐", "厨房", 0, "吃留餐"),
    ("把昨晚留下的小餐包热一下", "住处", 0, "吃留餐"),
    ("用留好的鸡蛋炒一份米饭", "厨房", 0, "现做现吃"),
    ("买一份加热的香草小餐包", "住处", 9, "外食"),
])
async def test_named_breakfast_only_uses_the_actual_serving(lunch, title, location, cost, food):
    p, now = lunch, lunch.now()
    p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 1})
    p.ctx.llm.generate.return_value = choice(title=title, location=location, cost=cost)
    await p.living.choose_activity(now)
    assert p.ctx.llm.generate.await_count == 1
    assert "cook和meal必填food" in p.ctx.llm.generate.await_args.args[0]
    p.engine.advance(now + timedelta(minutes=35))
    meal = next(r for r in p.store.all("plan") if r["kind"] == "meal")
    assert meal["food"] == food and meal["status"] == "completed"
    assert p.engine.wallet.pantry() == {"id": "pantry", "raw": int(food != "现做现吃"), "ready": int(food != "吃留餐")}
    assert sum(r["amount"] for r in p.store.all("payment")) == -cost


@pytest.mark.parametrize("title", ["在厨房揉面发酵，烤一炉香草小餐包", "照着发酵笔记做一炉餐包，逐条对照调整做法"])
async def test_finished_batch_is_not_yet_a_meal(lunch, title):
    p, now = lunch, lunch.now()
    p.store.put("state", {**p.engine.state(), "hunger": 12})
    p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 0})
    p.ctx.llm.generate.return_value = choice(kind="cook", title=title)
    await p.living.choose_activity(now)
    assert p.ctx.llm.generate.await_count == 1
    assert p.engine.current(now)["food"] == "做好留餐"
    p.engine.advance(now + timedelta(minutes=20))
    assert p.engine.wallet.pantry() == {"id": "pantry", "raw": 0, "ready": 1}
    assert p.engine.state()["hunger"] >= 12


@pytest.mark.parametrize("title", ["把揉好的面团放进冰箱，准备明天烤一炉面包", "给同事蒸一屉包子", "洗切蔬菜"])
def test_do_not_guess_a_ready_batch_from_ingredients_or_a_gift(plugin, title):
    from maiweave.core.models import ActivityChoice
    activity = ActivityChoice(kind="cook", title=title, location="厨房", motivation="提前准备", minutes=30)
    with pytest.raises(ValueError, match="请补全 cook"):
        plugin.engine.wallet.food_action(activity)


@pytest.mark.parametrize("delay,food,title,linked", [
    (0, "现做现吃", "把备好的豆角炒熟当午饭", True),
    (0, "做好留餐", "把刚备好的豆角焖熟留作午饭", True),
    (0, "现做现吃", "煮一碗面", False),
    (0, "现做现吃", "用切好的萝卜煮汤", False),
    (120, "现做现吃", "用切好的豆角做午饭", False),
])
async def test_finish_preparation_only_when_using_it(lunch, delay, food, title, linked):
    p = lunch
    plan, end = finish(p, p.now() - timedelta(minutes=30), "给午饭备好豆角", kind="cook")
    p.store.put("plan", {**plan, "food": "备料"})
    memory(p, "备菜", end, kind="cook", activity="备料", subject="豆角", experience_id=plan["experience_id"],
           next_action="用备好的豆角做午饭")
    p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 0})
    now = end + timedelta(minutes=delay)
    set_time(p, now)
    p.ctx.llm.generate.return_value = choice(title=title, food=food, kind="cook" if food == "做好留餐" else "meal")
    await p.living.choose_activity(now)
    assert p.ctx.llm.generate.await_count == 1
    scheduled = p.engine.current(now)
    assert scheduled.get("continuation_id", "") == ("备菜" if linked else "")
    p.engine.advance(now + timedelta(minutes=20))
    assert bool(p.continuity.open_continuations(now + timedelta(minutes=20))) is not linked


@pytest.mark.parametrize("hour,minute", [(19, 30), (23, 45)])
def test_take_next_days_lunchbox_without_mistaking_unnamed_old_servings(plugin, hour, minute):
    p, now = plugin, plugin.now()
    w = p.engine.wallet
    p.store.put("runtime", {"id": "pantry", "raw": 1, "ready": 2})
    start = now.replace(hour=hour, minute=minute)
    plan, end = finish(p, start, title="给自己做明天的便当", kind="cook")
    w.settle_food({**plan, "food": "做好留餐"})
    assert not w.pack_for_shift(start)
    morning = (start + timedelta(days=1)).replace(hour=8)
    assert w.pack_for_shift(morning) == plan["title"]
    w._apply_food("吃便当")
    assert not w.pack_for_shift(morning) and not w.pantry_notes()["ready"]
    assert w.pantry() == {"id": "pantry", "raw": 0, "ready": 2}


@pytest.mark.parametrize("kind,one,two", [("meal", "鸡蛋青菜挂面早餐", "午餐煮鸡蛋青菜挂面"),
                                           ("leisure", "热茶和旅行随笔", "泡壶茶读两篇旅行随笔")])
def test_repeated_dish_or_hobby_is_a_hint_only(plugin, kind, one, two):
    now = plugin.now()
    rows = [dict(kind=kind, title=name, subject=name if kind != "meal" else "", autonomous=True, simulation=True,
                 elapsed_seconds=1200, start=(now - timedelta(hours=i+1)).isoformat(),
                 end=(now - timedelta(hours=i)).isoformat()) for i, name in enumerate((one, two))]
    _, repeated = planning_preferences([], rows, now, plugin.engine.time)
    assert one in repeated and "2次" in repeated
    assert not planning_preferences([], [{**rows[0], "goal_id": "作品"}, rows[1]], now, plugin.engine.time)[1]


def test_unnamed_practice_keeps_the_last_real_task(plugin):
    now = plugin.now().replace(hour=19)
    rows = [dict(kind="leisure", title=t, activity_label="弹吉他", subject=s, autonomous=True, simulation=True,
                 elapsed_seconds=1200, start=(now - timedelta(hours=i+1)).isoformat(),
                 end=(now - timedelta(hours=i)).isoformat()) for i, (t, s) in enumerate([
                     ("给吉他做清洁和调音", "吉他"), ("弹一会儿吉他，练分解和弦", ""), ("在住处轻弹吉他", "")])]
    _, repeated = planning_preferences([], rows, now, plugin.engine.time)
    assert "近24小时3次" in repeated and "清洁和调音" in repeated


@pytest.mark.parametrize("hour,place", [(23, "住处"), (1, "卧室"), (0, "厨房")])
async def test_already_home_does_not_go_home_again(lunch, hour, place):
    p = lunch
    p.config.life.schedule_enabled = True
    p.config.life.sleep_hour = hour
    bedtime = p.now().replace(hour=hour)
    now = bedtime - timedelta(minutes=4)
    set_time(p, now)
    p.store.put("state", {**p.engine.state(), "location": place})
    assert "已经在家" in await p.living.choose_activity(now)
    assert not p.store.all("plan")
    p.engine.advance(bedtime)
    await p.living.choose_activity(bedtime)
    assert any(q["kind"] == "sleep" for q in p.store.all("plan"))
    p.ctx.llm.generate.assert_not_awaited()
