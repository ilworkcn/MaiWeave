"""跨日自主选择、同一件事的分享和真正的接续。"""
import json
from datetime import timedelta

import pytest

from test_activity_connections import set_time
from test_daily_sharing import event, receipt
from test_life_scenes import answer, memory, outcome
from test_plugin import plugin


async def test_preferences_seen_once_across_kinds_and_days(plugin):
    p = plugin
    now = p.now().replace(hour=9, minute=0)
    set_time(p, now)
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    with p.store.db:
        for key, score, samples in (("study", 2, 1), ("leisure", 4, 3)):
            p.store.put("preference", dict(id=key, session_id="", activity="绘画", samples=samples, score=score))
        p.store.put("preference", dict(id="private", session_id="private", activity="私下爱好", samples=5, score=5))
    p.ctx.llm.generate.return_value = answer(p, title="给绿植浇水", kind="leisure", minutes=15,
                                             location="住处", motivation="摸到盆里有点干")
    await p.living.choose_activity(now)
    prompt = p.ctx.llm.generate.call_args.args[0]
    preferences = json.JSONDecoder().raw_decode(prompt.split('"preferences": ', 1)[1])[0]
    assert preferences == [{"activity": "绘画", "score": 3.5}]
    assert "私下爱好" not in prompt
    assert p.ctx.llm.generate.await_count == 1
    assert len(p.store.all("preference")) == 3


@pytest.mark.parametrize("session,sent,hours,expected", [
    ("a", True, 22, "散步"), ("a", False, 1, "写作"), ("other", True, 1, "写作"), ("a", True, 25, "写作")])
def test_same_subject_different_activity(plugin, session, sent, hours, expected):
    p, now = plugin, plugin.now()
    note, walk = event(p, now, "写作", 6), event(p, now, "散步", 5)
    note.update(summary="给冬日花束的速写加上配色笔记")
    receipt(p, now - timedelta(hours=hours), "绘画", session, sent)
    with p.store.db:
        row = p.store.get("share_receipt", "receipt-" + session)
        p.store.put("share_receipt", {**row, "sent_text": "画了一张冬日花束，手套忘记摘了"})
        for item in (note, walk):
            plan = p.store.get("plan", item["plan_id"])
            p.store.put("plan", {**plan, "status": "cancelled"})

    def select(*args):
        return p.living.select_share(args, "a", now)[0]

    assert p.living.share_activity(select(note, walk)) == expected
    assert select(note) is note
    assert select(dict(note, _previous="对方听过的前情"), walk)["id"] == note["id"]
    assert select(dict(note, importance=7), walk)["id"] == note["id"]


async def test_unfinished_work_survives_more_than_twelve_ideas(plugin):
    p = plugin
    now = p.now().replace(hour=10, minute=0)
    set_time(p, now)
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    memory(p, "船", now - timedelta(days=4), subject="木制帆船", activity="手工",
           next_action="把船帆装好", completed=False)
    for i in range(15):
        memory(p, f"随想{i}", now - timedelta(minutes=i))
    choices = p.continuity.open_continuations(now)
    assert len(choices) == 12 and "船" in {r["id"] for r in choices}
    p.ctx.llm.generate.return_value = answer(p, title="给小船装上帆", kind="leisure", minutes=20,
                                             location="住处", motivation="把它做好", continuation_id="船")
    await p.living.choose_activity(now)
    plan, = p.store.all("plan")
    assert plan["continuation_id"] == "船"
    end = p.engine.time(plan["end"])
    p.engine.advance(end)
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity="手工", subject="小船", summary="小船装好了帆"))
    await p.continuity.reflect(plan["id"], end)
    work = p.store.get("activity_memory", "船")
    assert work["completed"] and work["subject"] == "木制帆船"
    assert "船" not in {r["id"] for r in p.continuity.open_continuations(end)}


def test_preference_recovers_and_recent_topics_cross_midnight(plugin):
    from maiweave.life.scenes import planning_preferences

    now = plugin.now().replace(hour=0, minute=25, second=0)
    prefs = [{"activity": "绘画", "score": 4, "samples": 6}, {"activity": "写作", "score": -3, "samples": 1}]

    def done(age, activity, subject, **fields):
        at = now - timedelta(hours=age)
        return dict({"status": "completed", "start": (at - timedelta(minutes=25)).isoformat(), "end": at.isoformat(),
                     "autonomous": True, "simulation": True, "kind": "leisure", "activity_label": activity,
                     "subject": subject, "elapsed_seconds": 1500}, **fields)

    completed = [done(24.5, "绘画", "冬日花束速写"), done(48, "写作", "冬日花束的配色笔记")]
    def plan(at, rows):
        scores, repeated = planning_preferences(prefs, rows, at, plugin.engine.time)
        return {r["activity"]: r["score"] for r in scores}, repeated

    scores, repeats = plan(now, completed)
    assert "冬日花束" in repeats and "相近时段2次" in repeats
    assert scores["写作"] == -3 and 0 < scores["绘画"] < 4
    other_hour, _ = plan(now, [done(15, "绘画", "冬日花束速写")])
    assert other_hour["绘画"] > scores["绘画"]
    assert plan(now + timedelta(days=3), completed) == ({"绘画": 4, "写作": -3}, "")
    excluded = [done(1, "绘画", "冬日花束速写", **extra) for extra in (
        {"participants": ["朋友"]}, {"session_id": "private"}, {"book_id": "book"},
        {"goal_id": "goal"}, {"continuation_id": "painting"}, {"routine_id": "week"}, {"autonomous": False}, {"elapsed_seconds": 0},
        {"kind": "work"}, {"simulation": False})]
    assert plan(now, excluded) == ({"绘画": 4, "写作": -3}, "")
    work = done(1, "绘画", "冬日花束速写", experience_id="first")
    scores, _ = planning_preferences(prefs, [work], now, plugin.engine.time,
                                     [{"experience_id": "first", "completed": False}])
    assert scores[0]["score"] == prefs[0]["score"] == 4


async def test_lunch_at_next_shift_does_not_budget_the_same_trip_twice(plugin):
    from maiweave.core.models import PlanInput

    p = plugin
    now = p.now().replace(hour=12, minute=0, second=0, microsecond=0)
    set_time(p, now)
    p.config.life.autonomous = True
    for place in ("大学", "书店"):
        row = p.spatial.save_place(place, False, "工作学习")
        p.spatial.save_route("street", row["id"], 15, "步行")
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "location": "大学", "hunger": 60})
    job = p.spatial.schedule(PlanInput(title="店内值班", kind="work", location="书店",
                             start=(now + timedelta(hours=1)).isoformat(),
                             end=(now + timedelta(hours=5)).isoformat()), "", now)
    assert p.engine.free_minutes(now) == 30
    p.ctx.llm.generate.return_value = answer(p, title="到书店吃一份外卖", kind="meal", food="外食",
                                             cost=16, minutes=25, location="书店", motivation="趁换班前吃午饭")
    status = await p.living.choose_activity(now)
    assert "外卖" in status
    plans = p.store.plans_in("scheduled", "active")
    trip, = [r for r in plans if r["kind"] == "travel"]
    meal, = [r for r in plans if r["kind"] == "meal"]
    assert trip["location"] == "书店" and trip["end"] == meal["start"]
    assert (meal["start"][11:16], meal["end"][11:16]) == ("12:30", "12:55")
    assert p.ctx.llm.generate.await_count == 1
    p.engine.advance(now + timedelta(hours=1, minutes=1))
    assert p.store.get("plan", job["id"])["status"] == "active"
    assert p.store.get("plan", meal["id"])["status"] == "completed"


@pytest.mark.parametrize("text", [
    "给常聊的朋友发条消息", "在卧室给最近聊得来的聊天对象发条消息",
    "把干花小挂饰照片发给一位喜欢手工的朋友看看", "把小样照片发给最近常聊的人",
    "把照片发给刚刚聊过窗花的人", "给最近聊得来的朋友发一张今年喜欢的散步照片",
])
def test_simulated_friend_messages_stay_out_of_planning_and_shares(text):
    from maiweave.life.scenes import imagined_contact, local_detail, usable_experience

    assert imagined_contact(text)
    assert local_detail("给小样拍照留念，" + text) == "给小样拍照留念"
    assert not usable_experience({"source": "simulated", "summary": text})
    assert usable_experience({"source": "observed", "summary": text})
    assert not imagined_contact("给朋友拍照留念，顺手把报销表发给财务")
    assert not imagined_contact("和常聊的朋友在公园当面聊天")


@pytest.mark.parametrize("text,expected", [
    ("给常聊的朋友发条消息，讲讲今天花店重写贺卡的小插曲", ""),
    ("给一位最近想起的同学发条消息，问问她元旦有没有空，发完就收起手机", ""),
    ("把窗花小照发给刚刚聊过窗花的人，附一句贴好了，发完就把手机放到一边", ""),
    ("附一句窗花和纸样的搭配想法，发完就把手机放到一旁", ""),
    ("把两款小样摆好，拍张照片发给朋友，问问对方哪款顺眼，发完就放下手机", "把两款小样摆好"),
    ("收好花束，把照片发给朋友，附一句节日问候，回到厨房洗碗", "收好花束，回到厨房洗碗"),
    ("把手工纸分发给小朋友，讲讲怎么折纸", "把手工纸分发给小朋友，讲讲怎么折纸"),
    ("和同学当面聊天，问问她周末要不要一起散步", "和同学当面聊天，问问她周末要不要一起散步"),
    ("给顾客的卡片附一句祝福，写好称呼", "给顾客的卡片附一句祝福，写好称呼"),
])
def test_simulated_messages_do_not_leave_a_detached_caption(text, expected):
    from maiweave.life.scenes import local_detail

    assert local_detail(text) == expected


def test_empty_subjects_do_not_group_unrelated_tasks_by_location(plugin):
    from maiweave.life.scenes import planning_preferences

    now = plugin.now()
    plans = [dict(title=t, kind="leisure", activity_label="手工", autonomous=True, simulation=True,
                  start=(now - timedelta(hours=1)).isoformat(), end=now.isoformat(), elapsed_seconds=1200)
             for t in ("在卧室台灯下补一颗纽扣", "在卧室台灯下写几行日记")]
    _, hint = planning_preferences([], plans, now, plugin.engine.time)
    assert not hint


async def test_replyer_uses_selected_share_instead_of_other_recent_events(plugin):
    from maiweave.core.models import ExperienceInput

    p, now = plugin, plugin.now()
    p.config.life.schedule_enabled = False
    p.config.context.private_chars = 1200
    p.config.context.private_mode = 3
    p.chat_context.kinds.update(a="private", b="private")
    p.chat_context.proactive_turns.update({"a", "b"})
    selected = p.engine.record_experience(ExperienceInput(summary="顾客接受了替代花材", importance=5,
        score_reason="有小转折", source="observed", evidence="当班", occurred_at=now.isoformat()), "a", now)
    p.engine.record_experience(ExperienceInput(summary="给干花挂饰拍照", importance=5,
        score_reason="光线很好", source="observed", evidence="拍照", occurred_at=now.isoformat()), "a", now)
    with p.store.db:
        p.store.put("experience", {**selected, "share_point": "以为会被挑理，换成洋桔梗后客人却很喜欢"})
    p.living.receipts.accept("share1", {"session": "a", "experience_id": selected["id"],
                            "notice": False, "topic": selected["summary"]}, now)
    p.living.receipts.turn["a"] = "share1"
    p.living.receipts.observe("a", [{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "call_id": "c"}}])
    text = p.chat_context.build("a", stage="回复", text="最近做了什么")
    assert "顾客接受了替代花材" in text and "洋桔梗" in text
    assert "干花挂饰" not in text and len(text) <= 1200
    assert "洋桔梗" not in p.chat_context.build("b", stage="回复")
    with p.store.db:
        p.store.put("share_receipt", {**p.store.get("share_receipt", "share1"), "outcome": "实际已发送"})
    assert "本次主动分享" not in p.chat_context.build("a", stage="回复")


async def test_self_messages_are_identified_in_share_history(plugin):
    p = plugin
    p.ctx.db.get.return_value = [
        {"timestamp": "12:00", "user_nickname": "店员", "processed_plain_text": "有两款", "user_id": 7, "account_id": "7"},
        {"timestamp": "11:55", "user_nickname": "客人", "processed_plain_text": "有吗", "user_id": 8, "account_id": "7"},
    ]
    history = await p.living.receipts.recent_chat("a")
    assert [r["人物"] for r in history] == ["客人", "自己"]
