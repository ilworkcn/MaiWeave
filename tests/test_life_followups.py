"""同一件事的进度、各聊天的兴趣和连续班次内的用餐。"""
from datetime import timedelta

import pytest

from maiweave.core.models import PlanInput
from maiweave.core.engine import LifeEngine
from test_activity_connections import set_time
from test_daily_sharing import event
from test_life_scenes import answer, finish, memory, outcome
from maiweave.life.scenes import lookup_target
from test_plugin import plugin


@pytest.mark.parametrize("mode,during", [
    ("自然交流", "来信"), ("主动表达", "来信"), ("自然交流", "选题"), ("主动表达", "选题"), ("主动表达", "撰写"),
])
async def test_private_message_takes_priority_over_an_ordinary_story(plugin, monkeypatch, mode, during):
    from test_proactive_modes import prepare

    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.mode = mode
    if during == "来信":
        p.chat_schedule.mark("chat-a", now - timedelta(minutes=2), user_id="读者")
    elif during == "选题":
        generate = p.ctx.llm.generate.side_effect

        async def decide(*args, **kwargs):
            p.chat_schedule.mark("chat-a", now + timedelta(seconds=1), user_id="读者")
            return await generate(*args, **kwargs)
        p.ctx.llm.generate.side_effect = decide
    else:
        async def draft(*args, **kwargs):
            p.chat_schedule.mark("chat-a", now + timedelta(seconds=2), user_id="读者")
            return {"success": True, "text": "读到一段新故事。"}
        p.ctx.maisaka.reply.generate.side_effect = draft
    await p.living.share(now)
    p.ctx.send.text.assert_not_awaited()
    p.ctx.maisaka.proactive.trigger.assert_not_awaited()
    assert not p.living.receipts.sent_times("chat-a", now.tzinfo)
    if during == "来信":
        p.ctx.llm.generate.assert_not_awaited()
        p.chat_schedule.mark("other", now + timedelta(minutes=17), user_id="另一位")
        await p.living.share(now + timedelta(minutes=18))
        assert p.store.all("share_receipt")


@pytest.mark.parametrize("offer", [False, True])
async def test_rest_day_has_today_choices_and_tomorrows_shift(plugin, offer):
    from maiweave.core.models import Occupation, WeeklyDuty

    p = plugin
    now = p.now().replace(year=2026, month=12, day=20, hour=8, minute=37, second=0, microsecond=0)
    set_time(p, now)
    p.config.life.autonomous = True
    p.config.life.work_rest_mode = "指定休息日"
    p.config.life.work_rest_days = ["周日"]
    duty = WeeklyDuty(kind="work", title="早班", location="花店", weekdays=[0],
                      start_time="09:00", duration_minutes=480)
    p.rhythm.apply_occupation("花店员工", Occupation(name="花店员工", duties=[duty]), {}, now)
    p.rhythm.materialize(now)
    if offer:
        memory(p, "代班", now - timedelta(hours=2), kind="work", subject="临时帮工", location="住处",
               activity="整理资料", next_action="替人核稿半小时", completed=False, hourly_pay=25)
    p.ctx.llm.generate.side_effect = [answer(p, title="核稿" if offer else "洗衣服", location="住处",
        kind="work" if offer else "leisure", minutes=30, motivation="今天有空", continuation_id="代班" if offer else "")]
    await p.living.choose_activity(now)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "明天 09:00" in prompt and "固定工作休息日" in prompt
    assert ("/work" in prompt) == offer
    assert "本次最多180分钟" in prompt
    assert p.ctx.llm.generate.await_count == 1
    assert p.engine.current(now)["kind"] == ("work" if offer else "leisure")


@pytest.mark.parametrize("day,expected", [(22, "明天没有固定班次"), (23, "固定工作休息日")])
async def test_midweek_break_uses_the_roster_not_only_selected_rest_days(plugin, day, expected):
    from maiweave.core.models import Occupation, WeeklyDuty

    p = plugin
    now = p.now().replace(year=2026, month=12, day=day, hour=20, minute=0, second=0, microsecond=0)
    set_time(p, now)
    p.config.life.autonomous = True
    p.config.life.work_rest_mode = "指定休息日"
    p.config.life.work_rest_days = ["周日"]
    duty = WeeklyDuty(kind="work", title="白班", location="花店", weekdays=[0, 1, 3], start_time="09:00", duration_minutes=480)
    p.rhythm.apply_occupation("花店员工", Occupation(name="花店员工", duties=[duty]), {}, now)
    p.rhythm.materialize(now)
    p.ctx.llm.generate.return_value = answer(p, title="听音乐", kind="leisure", minutes=20,
                                              location="住处", motivation="晚上放松一下")
    await p.living.choose_activity(now)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert expected in prompt
    if day == 23:
        assert "明天 09:00" in prompt and "明天没有固定班次" not in prompt


async def test_off_duty_notes_are_not_a_second_unpaid_shift(plugin):
    from maiweave.core.models import Occupation, WeeklyDuty

    p = plugin
    now = p.now().replace(year=2026, month=12, day=21, hour=7, minute=40, second=0, microsecond=0)
    set_time(p, now)
    p.config.life.autonomous = True
    duty = WeeklyDuty(kind="work", title="早班", location="花店", weekdays=[0], start_time="09:00", duration_minutes=480)
    p.rhythm.apply_occupation("花店员工", Occupation(name="花店员工", duties=[duty]), {}, now)
    p.rhythm.materialize(now)
    memory(p, "早班便签", now - timedelta(hours=12), kind="work", activity="早班准备", subject="工作交接便签",
           next_action="到店向带班确认水位", completed=False)
    p.ctx.llm.generate.side_effect = [
        answer(p, title="趁早班前把要问的问题再列一遍", kind="work", minutes=20, location="住处", motivation="准备上班"),
        answer(p, title="透透气", kind="leisure", minutes=20, location="住处", motivation="出门前放松一下")]
    await p.living.choose_activity(now)
    prompt = p.ctx.llm.generate.call_args_list[0].args[0]
    assert "/work" not in prompt and "到店向带班确认水位" not in prompt
    assert p.engine.current(now)["kind"] == "leisure"
    assert len([r for r in p.store.all("plan") if r["kind"] == "work" and not r.get("routine_id")]) == 0


def test_personal_checkin_does_not_recount_a_pending_work_question(plugin):
    from maiweave.core.models import ExperienceInput

    p, now = plugin, plugin.now()
    p.chat_context.kinds["a"] = "private"
    p.config.context.private_mode = 3
    p.chat_context.proactive_turns.add("a")
    item = p.engine.record_experience(ExperienceInput(summary="打算问带班换水频次", importance=5,
        score_reason="还有疑问", source="observed", evidence="便签", occurred_at=now.isoformat()), "a", now)
    with p.store.db:
        p.store.put("experience", {**item, "details": {"手头工作": "花材", "下次接着做": "问带班换水频次"}})
    p.living.receipts.accept("ask", {"session": "a", "personal": "问近况", "notice": True, "topic": "问近况"}, now)
    p.living.receipts.turn["a"] = "ask"
    p.living.receipts.observe("a", [{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "call_id": "c"}}])
    text = p.chat_context.build("a", stage="回复", text="上次的进展怎么样了")
    assert "换水频次" not in text and "对方的近况" in text
    p.chat_context.proactive_turns.clear()
    assert "换水频次" in p.chat_context.build("a", stage="回复", text="上次的进展怎么样了")


async def test_reuse_recent_study_topics_without_exposing_private_searches(plugin, monkeypatch):
    from unittest.mock import AsyncMock

    p = plugin
    now = p.now().replace(hour=14)
    set_time(p, now)
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    p.config.world.explore_enabled = True
    p.config.world.explore_daily_limit = 8
    monkeypatch.setattr(p.world, "search_status", AsyncMock(return_value={"ready": True}))
    for title, hours, session, status in [
        ("室内散步办法", 4, "", "已完成"), ("私聊的搜索", 5, "a", "已完成"),
        ("没查到的内容", 6, "", "无资料"), ("昨天查的内容", 28, "", "已完成"),
        ("一周前查的内容", 168, "", "已完成"),
    ]:
        p.store.put("research_task", {"id": title, "at": (now - timedelta(hours=hours)).isoformat(),
                    "autonomous": True, "session_id": session, "subject": title, "query": "旧检索词", "status": status})
    p.ctx.llm.generate.return_value = answer(p, title="照着早上查的方法在客厅慢走", kind="leisure",
                                             minutes=20, location="住处", motivation="活动一下")
    await p.living.choose_activity(now)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "室内散步办法" in prompt and "昨天查的内容" in prompt
    assert not any(t in prompt for t in ("私聊的搜索", "没查到的内容", "一周前查的内容", "旧检索词"))
    assert p.engine.current(now)["kind"] == "leisure" and p.ctx.llm.generate.await_count == 1


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
@pytest.mark.parametrize("age,description", [(3, "3分钟前"), (240, "约4小时前，按回忆说")])
async def test_finished_story_does_not_take_the_place_and_action_of_the_next_plan(plugin, monkeypatch, mode, age, description):
    from test_proactive_modes import prepare

    p = plugin
    now = prepare(p, monkeypatch)
    monkeypatch.setattr(p, "now", lambda: now)
    p.config.proactive.mode = mode
    with p.store.db:
        for event in p.store.all("experience"):
            p.store.put("experience", {**event, "summary": "在书桌前做好了纸吊牌", "share_point": "边角刚好能拼出一片叶子",
                                       "occurred_at": (now - timedelta(minutes=age)).isoformat()})
        p.store.put("state", {**p.engine.state(), "location": "厨房"})
    p.engine.create_plan(PlanInput(title="在厨房煮面条装便当", kind="cook", location="厨房",
        start=now.isoformat(), end=(now + timedelta(minutes=30)).isoformat()), "", now)
    await p.living.share(now)
    method = p.ctx.maisaka.proactive.trigger if mode == "自然交流" else p.ctx.maisaka.reply.generate
    intent = method.await_args.args[1]
    assert "纸吊牌" in intent and "煮面条" not in intent and description in intent
    if mode == "自然交流":
        row, = p.store.session_receipts("chat-a")
        p.living.receipts.turn["chat-a"] = row["id"]
        p.living.receipts.observe("chat-a", [{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "call_id": "c"}}])
        p.chat_context.kinds["chat-a"] = "private"
        p.chat_context.proactive_turns.add("chat-a")
        text = p.chat_context.build("chat-a", stage="回复")
        assert "纸吊牌" in text and "厨房" not in text and description in text


async def test_only_pending_story_reaches_planner_after_a_silent_choice(plugin):
    p = plugin
    now = p.now()
    session = "a"
    p.chat_context.kinds[session] = "private"

    def message(text):
        return {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": text}]}

    def task(name, number, topic):
        return message(f'<plugin_proactive_task id="proactive:{name}:{number}" plugin_id="{name}">{topic}</plugin_proactive_task>')

    old = task("ilworkcn.maiweave", 1, "折纸书签")
    other = task("elsewhere", 2, "别的任务")
    live = task("ilworkcn.maiweave", 3, "走廊散步")
    human = message('<message msg_id="a">聊聊今天吃的饭</message>')
    history = [old, other, human, live]
    tools = [{"function": {"name": n}} for n in ("reply", "wait", "stop", "maiweave_query")]
    p.living.receipts.accept("proactive:ilworkcn.maiweave:3", {
        "session": session, "record_id": "walk", "experience_id": "walk", "notice": False, "topic": "走廊散步"}, now)
    result = await p.planner_context(session_id=session, items=history, tool_definitions=tools)
    assert result["modified_kwargs"]["items"] == [other, human, live]
    assert history == [old, other, human, live]
    assert p.living.receipts.turn[session] == "proactive:ilworkcn.maiweave:3"
    assert [t["function"]["name"] for t in result["modified_kwargs"]["tool_definitions"]] == ["reply", "wait", "stop"]
    ordinary = await p.planner_context(session_id=session, items=[old, live, human], tool_definitions=tools)
    actual = ordinary["modified_kwargs"]["items"]
    assert old not in actual and live not in actual and human in actual
    assert any(item.get("meta", {}).get("item_id") == "maiweave-life-context" for item in actual)
    assert not p.living.receipts.turn[session]


def checked(p, now, key, title, subject, hours=1):
    end = now - timedelta(hours=hours)
    with p.store.db:
        p.store.put("plan", dict(id=key, session_id="", kind="leisure", title=title, subject=subject,
            start=(end - timedelta(minutes=15)).isoformat(), end=end.isoformat(), status="completed",
            autonomous=True, simulation=True, elapsed_seconds=900, experience_id="经历" + key, changes=[],
            location="住处", participants=[], motivation="了解场馆", cost=0))


def test_two_names_one_visit_and_stale_checks(plugin):
    p, now = plugin, plugin.now().replace(hour=8)
    memory(p, "旧", now - timedelta(days=1), subject="青禾博物馆开放时间与预约要求",
           next_action="如果今天上班前来得及，再拨一次馆方电话确认上午是否开放", completed=False,
           next_date=(now.date() - timedelta(days=1)).isoformat())
    memory(p, "新", now - timedelta(hours=11), subject="青禾市博物馆开放时间和入馆预约要求",
           next_action="出门前用公众号核对青禾市博物馆开放时段、预约和证件", completed=False, next_date=str(now.date()))
    memory(p, "画", now - timedelta(days=5), subject="青禾博物馆", activity="画画", next_action="继续给门厅上色", completed=False)
    memory(p, "参观", now, subject="青禾博物馆", next_action="周日去看新展览", completed=False)
    memory(p, "别馆", now, subject="白石博物馆预约办法", next_action="查白石博物馆预约办法", completed=False)
    def ids():
        return {m["id"] for m in p.continuity.open_continuations(now)}
    assert ids() == {"新", "画", "参观", "别馆"}
    checked(p, now, "1", "打电话问青禾博物馆开不开", "青禾博物馆开放时间与预约要求", 26)
    checked(p, now, "2", "查青禾市博物馆的开放公告和预约办法", "青禾市博物馆开放时间和入馆预约要求", 11)
    assert ids() == {"画", "参观", "别馆"}


def test_waiting_for_information_uses_one_slot(plugin):
    p, now = plugin, plugin.now()
    for i, name in enumerate(("青禾博物馆", "青禾市博物馆")):
        memory(p, str(i), now - timedelta(hours=4-i), subject=name + "开放时间", next_action=f"查查{name}的预约要求")
    assert [m["id"] for m in p.continuity.open_continuations(now)] == ["1"]


def stories(p, now, replies=()):
    for i, (summary, text) in enumerate((
            ("画了两张冬日花束小稿，比较枝叶轮廓", "画完冬日花束，枝叶往右伸的那张更顺眼"),
            ("给冬日花束疏枝小稿写了心得，没改画", "看了眼昨天的冬日花束小稿，旁边那根细枝可以擦掉"))):
        at = now - timedelta(days=4-i)
        row = dict(id="旧" + str(i), session="a", sent_at=at.isoformat(), share_activity=("绘画", "写作")[i],
                   topic=summary, sent_text=text, experience_id=f"前作{i}")
        if i < len(replies):
            row.update(response_text=replies[i], followup="answered")
        p.store.put("share_receipt", row)
    item = event(p, now, "阅读", 5)
    item.update(summary="在图书馆翻花艺图册，留意枝叶搭配和周围留白。", share_point="原来那张右伸版也不用再添一枝。",
                next_action="试摆右伸细枝，看看哪种轮廓更顺眼。")
    return item


@pytest.mark.parametrize("replies", [(), ("想看看，发张图", "给我看看成品")])
def test_third_angle_same_topic_with_no_interest_in_text(plugin, replies):
    p, now = plugin, plugin.now()
    recipient = {"场景": "私聊", "有效亲密度": 3}
    item = stories(p, now, replies)
    other = event(p, now, "散步", 4)
    other.update(summary="散步时遇见一只跟着风筝跑的小狗", share_point="小狗追着风筝转了一整圈")
    def choices(*items):
        return p.living.share_candidates(items, "a", now, recipient)
    assert choices(item, other) == [other]
    assert not choices(item)
    assert p.living.share_candidates([item], "elsewhere", now, recipient) == [item]
    assert choices({**item, "importance": 8})
    assert choices({**item, "previous_encounter_id": "前作0", "share_point": "遇到画里那位客人了"})[0]["_previous"]
    assert p.living.share_candidates([item], "a", now + timedelta(days=7), recipient)


def test_same_turn_of_phrase_cannot_link_two_different_projects(plugin):
    p, now = plugin, plugin.now()
    for i, (subject, text) in enumerate([
        ("拼色书签", "第二枚拼色书签也折完了，两枚方向不一样，本来想拆了重折，想想算了"),
        ("桌面收纳盒", "午饭后拿旧纸折了几个桌面收纳盒，后面发现高矮不齐，不过懒得拆了重折"),
    ]):
        p.store.put("share_receipt", dict(id=str(i), session="a", experience_id=f"旧{i}", share_subject=subject,
                    topic=subject, sent_text=text, sent_at=(now - timedelta(hours=4-i)).isoformat()))
    audience = {"场景": "私聊", "有效亲密度": 3}
    item = dict(id="跳舞", summary="午饭后跟着音乐跳舞，后面发现总是同手同脚。", share_point="后面发现自己跳出了操场热身的样子。",
                occurred_at=now.isoformat(), importance=4, details={})
    assert p.living.share_candidates([item], "a", now, audience)
    item.update(summary="画了一幅桌面收纳盒和杯子的静物速写。", share_point="收纳盒的影子看上去是歪的。")
    picked, = p.living.share_candidates([item], "a", now, audience)
    assert "1次" in picked["_topic_note"] and "书签" not in picked["_topic_note"]


def test_shorter_work_title_needs_corroboration(plugin):
    p, now = plugin, plugin.now()
    stories(p, now)
    audience = {"场景": "私聊", "有效亲密度": 3}
    item = event(p, now, "手工", 5)
    plan = p.store.get("plan", item["plan_id"])
    with p.store.db:
        p.store.put("plan", {**plan, "subject": "花束画"})
    item.update(summary="给新画的一束花调整了花瓣遮挡和枝叶疏密。", share_point="叠在一起的花瓣后来越看越像真的。")
    assert not p.living.share_candidates([item], "a", now, audience)
    # 单独的同名物品、没有共同细节时，保留另一件新鲜事。
    item.update(summary="捡到一张花束画，背面是老店的价目表。", share_point="这张画背面还藏着一份旧菜单。")
    assert p.living.share_candidates([item], "a", now, audience)
    with p.store.db:
        r = p.store.get("share_receipt", "旧0")
        p.store.put("share_receipt", {**r, "sent_text": "那张冬日花束，枝叶往右伸的那版更顺眼。"})
    item.update(summary="在住处画完几张冬日配色的小速写，先试了偏冷的蓝灰。", share_point="总算调出满意的蓝灰色。")
    for subject in ("冬日配色小速写", "冬日画"):
        with p.store.db:
            p.store.put("plan", {**plan, "subject": subject})
        assert p.living.share_candidates([item], "a", now, audience)


def test_unrelated_subjects_still_count_the_activity_without_blocking_new_work(plugin):
    from maiweave.life.scenes import planning_preferences

    now = plugin.now().replace(hour=9)
    plans = [dict(title=t, subject=t, activity_label="摄影", kind="leisure", autonomous=True, simulation=True,
                  start=(now - timedelta(hours=i, minutes=20)).isoformat(), end=(now - timedelta(hours=i)).isoformat(),
                  elapsed_seconds=1200) for i, t in enumerate(("窗台绿植", "傍晚街景", "河岸"), 1)]
    prefs = [{"activity": "摄影", "samples": 5, "score": 4}]
    scores, hint = planning_preferences(prefs, plans, now, plugin.engine.time)
    assert "摄影" in hint and "3次" in hint
    assert 0 < scores[0]["score"] < 2
    scores, hint = planning_preferences(prefs, plans, now + timedelta(days=4), plugin.engine.time)
    assert not hint and scores[0]["score"] == 4


def shift(p, start, hours=8, *, balance=100, **patch):
    set_time(p, start)
    p.engine.wallet.set_opening(balance)
    job = p.engine.create_plan(PlanInput(title="书店值班", kind="work", location="书店",
                 start=start.isoformat(), end=(start + timedelta(hours=hours)).isoformat()), "", start)
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "location": "书店", "hunger": 5})
        p.store.put("plan", {**job, "pay": 240, "routine_id": "书店班", **patch})
    return job["id"]


@pytest.mark.parametrize("tomorrow", [False, True])
async def test_cooking_recall_has_the_next_actual_shift_only(plugin, tomorrow):
    p = plugin
    start = p.now().replace(year=2026, month=12, day=24, hour=18, minute=30, second=0, microsecond=0)
    plan, end = finish(p, start, title="备好明天上班前吃的饭", kind="cook")
    p.store.put("plan", {**plan, "food": "做好留餐", "autonomous": True})
    for title, session, hour in [("私人安排", "chat-a", 9), ("花店晚班", "", 12)]:
        if not session and not tomorrow:
            continue
        at = (start + timedelta(days=1)).replace(hour=hour, minute=0)
        p.engine.create_plan(PlanInput(kind="work", title=title, start=at.isoformat(),
                                     end=(at + timedelta(hours=2)).isoformat()), session, end)
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity="备餐", subject="面条", summary="留了一份面"))
    await p.continuity.reflect(plan["id"], end)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "私人安排" not in prompt
    assert ("12-25 12:00–14:00 花店晚班" if tomorrow else "已排的班次或课：暂无") in prompt
    assert p.ctx.llm.generate.await_count == 1


async def test_diary_after_late_shift_leaves_room_for_commute_and_dinner(plugin):
    p = plugin
    start = p.now().replace(hour=12, minute=0, second=0, microsecond=0)
    key = shift(p, start)
    when = start.replace(hour=21, minute=15)
    p.ctx.llm.generate.return_value = answer(p, start=when.isoformat(),
        end=(when + timedelta(minutes=15)).isoformat(), reason="回家吃过晚饭再写")
    await p.diary.arrange(start, p.spatial)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "下班一小时后" in prompt and "书店值班" in prompt
    assert p.ctx.llm.generate.await_count == 1
    entry, = [x for x in p.store.all("plan") if x["kind"] == "diary"]
    assert p.engine.time(entry["start"]) == when
    assert p.engine.time(p.store.get("plan", key)["end"]) == start + timedelta(hours=8)


async def test_midnight_keeps_exact_resolution_time(plugin, monkeypatch):
    from unittest.mock import AsyncMock
    from maiweave.core.models import ShiftScene

    p = plugin
    start = p.now().replace(hour=23, minute=41, second=27, microsecond=520766)
    key = shift(p, start)
    at = start + timedelta(minutes=1)
    p.engine.advance(at)
    scene = ShiftScene(task="整理新书", detail="还差两本", situation="日常", minutes=20, resolution="最后两本放回书架")
    monkeypatch.setattr(p.continuity, "ask", AsyncMock(return_value=scene))
    await p.continuity.start_shift(p.store.get("plan", key), at)
    end = at + timedelta(minutes=20)
    p.engine.advance(end)
    detail = p.store.get("plan", key)["shift_scene"]
    assert detail["done"] and detail["finished_at"] == end.isoformat()


@pytest.mark.parametrize("hour", [9, 12, 21])
async def test_meal_inside_original_shift_and_restart(plugin, hour):
    p = plugin
    start = p.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    key = shift(p, start)
    p.engine.advance(start + timedelta(hours=6))
    job = p.store.get("plan", key)
    assert job["status"] == "active" and job["shift_meal"]["food"] == "外食"
    assert p.engine.state()["hunger"] < 15 and p.engine.wallet.account()["balance"] == 85
    assert p.engine.state()["location"] == "书店"
    assert any(x["title"] == "班中用餐" for x in (await p.ui_life_timeline(key))["events"])
    end = start + timedelta(hours=8)
    LifeEngine(p.store, p.engine.timezone, start + timedelta(hours=6)).advance(end)
    p.engine.advance(end + timedelta(minutes=1))
    job = p.store.get("plan", key)
    assert job["status"] == "completed" and job["elapsed_seconds"] == 8 * 3600
    assert len(p.store.all("plan")) == 1
    assert sorted(r["amount"] for r in p.store.all("payment")) == [-15, 240]
    assert "班中用餐" in p.store.get("experience", job["experience_id"])["details"]
    assert not p.ctx.llm.generate.await_count


@pytest.mark.parametrize("case", ["packed", "offered", "private", "short", "broke", "cancelled"])
def test_offline_shift_sources_and_no_extra_charges(plugin, case):
    p = plugin
    start = p.now().replace(hour=9, minute=0)
    key = shift(p, start, hours=4 if case == "short" else 8, balance=2,
                participants=["同伴"] if case == "private" else [], status="cancelled" if case == "cancelled" else "scheduled")
    if case == "packed":
        p.store.put("runtime", dict(id="pantry", raw=2, ready=1, packed=1))
    if case == "offered":
        p.store.put("plan", {**p.store.get("plan", key), "title": "书店值班，包午餐"})
    p.engine.advance(start + timedelta(hours=8))
    job = p.store.get("plan", key)
    assert job.get("shift_meal", {}).get("food") == {"packed": "吃便当", "offered": "受招待"}.get(case)
    if case == "packed":
        assert not p.engine.wallet.pantry().get("packed") and p.engine.wallet.pantry()["ready"] == 1
    assert not [r for r in p.store.all("payment") if r["amount"] < 0]


@pytest.mark.parametrize("text,kind", [
    ("想看看你画的冬日花束", "想看样子"),
    ("为什么要擦掉那根细枝？", "追问过程"),
    ("我选往右伸的那个", "参与选择"),
    ("我觉得挺好呀", ""), ("好看", ""), ("没听懂，为什么", ""), ("先别再发给我看了", ""),
])
def test_only_specific_reply_counts_for_that_chat(plugin, text, kind):
    p, now = plugin, plugin.now()
    p.config.diary.chat_images_enabled = p.config.diary.image_service_enabled = True
    item = stories(p, now, ("想看看", text))
    rows = p.living.share_candidates([item], "a", now, {"场景": "私聊", "有效亲密度": 3})
    assert p.living.receipts.interest(p.store.get("share_receipt", "旧1")) == kind
    assert bool(rows) == (kind in {"追问过程", "参与选择"})
    if rows:
        assert kind in rows[0]["_topic_note"]
    assert not p.ctx.llm.generate.await_count


def test_photo_followup_and_conversation_stay_separate(plugin):
    p, now = plugin, plugin.now()
    item = stories(p, now)
    r = p.store.get("share_receipt", "旧1")
    r.update(sent_at=(now - timedelta(minutes=14)).isoformat(), expectation="随手分享")
    p.store.put("share_receipt", r)
    p.store.put("image_delivery", {"id": "图", "session_id": "a", "request_message_id": "问图",
                "status": "已发送", "at": now.isoformat(), "experience_id": r["experience_id"]})
    p.living.receipts.receive("a", "甲", "你今天怎么做饭？", now)
    assert p.living.receipts.share_feedback("a", now)[0]["这次回应"] == "想看样子"
    assert not p.living.receipts.share_feedback("b", now)
    p.living.receipts.receive("a", "甲", "冬日花束小稿为什么要改？", now)
    assert p.living.receipts.share_feedback("a", now)[0]["这次回应"] == "追问过程"
    assert "追问过程" in p.living.share_candidates([item], "a", now, {"场景": "私聊"})[0]["_topic_note"]


def test_same_job_and_background_do_not_merge_distinct_stories(plugin):
    p, now = plugin, plugin.now()
    stories(p, now)
    item = event(p, now, "工作", 5)
    item.update(summary="下班前给柜台补了三束小花束。", share_point="尤加利伸到提手边，也不用和每位客人握手吧。")
    reading = event(p, now, "绘画", 4)
    reading.update(summary="在住处画了几片叶子，没动花束小稿。", share_point="收笔轻一点，比剪出来的自然多了。")
    rows = p.living.share_candidates([item, reading], "a", now, {"场景": "私聊", "有效亲密度": 3})
    assert rows == [item, reading]


async def test_lookup_in_query_or_rephrased_title_does_not_cost_a_retry(plugin):
    p, now = plugin, plugin.now().replace(hour=10)
    set_time(p, now)
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    checked(p, now, "先前", "查青禾博物馆今天的开放公告", "青禾博物馆")
    p.ctx.llm.generate.return_value = answer(p, title="再查一下青禾市博物馆的预约入口", kind="leisure",
                                             minutes=10, location="住处", motivation="想逛展")
    assert "暂缓重复查证" in await p.living.choose_activity(now)
    assert len(p.store.all("plan")) == 1 and p.ctx.llm.generate.await_count == 1
    assert lookup_target("再上网看看", query="青禾市博物馆今天能否预约") == "青禾博物馆"
    assert not lookup_target("提交预约，核对门票", "青禾博物馆开放时间")


@pytest.mark.parametrize("action,keep", [
    ("明早打电话再问一次青禾市博物馆几点开馆", False),
    ("去青禾博物馆看展", True),
    ("给青禾博物馆的水彩画补上树影", True),
])
async def test_lookup_followup_closes_the_question_not_the_project(plugin, action, keep):
    p = plugin
    start = p.now().replace(hour=11)
    memory(p, "展览", start - timedelta(days=1), subject="青禾博物馆开放时间",
           next_action="请再查查青禾博物馆的开放公告", completed=False)
    plan, end = finish(p, start, title="查青禾市博物馆的预约和开放时间")
    p.store.put("plan", {**plan, "autonomous": True, "continuation_id": "展览"})
    p.ctx.llm.generate.return_value = answer(p, **outcome(subject="青禾市博物馆", activity="查阅",
             summary="查了最近的开放公告", completed=False, next_action=action, next_date=str(end.date())))
    await p.continuity.reflect(plan["id"], end)
    row = p.store.get("activity_memory", "展览")
    assert row["next_action"] == (action if keep else "")
    assert bool(row.get("next_date")) == keep


@pytest.mark.parametrize("ready,food", [(1, "吃留餐"), (0, "现做现吃")])
def test_long_shift_at_home_uses_existing_food_once(plugin, ready, food):
    p, start = plugin, plugin.now().replace(hour=9, minute=0)
    key = shift(p, start, balance=0, location="住处")
    p.store.put("runtime", {"id": "pantry", "ready": ready, "raw": 1})
    p.engine.advance(start + timedelta(hours=6))
    p.engine.advance(start + timedelta(hours=8))
    assert p.store.get("plan", key)["shift_meal"]["food"] == food
    assert p.engine.wallet.pantry()["ready"] == 0 and p.engine.wallet.pantry()["raw"] == ready
    assert [r["amount"] for r in p.store.all("payment")] == [240]


def test_early_hunger_and_reserved_bus_fare(plugin):
    p, start = plugin, plugin.now().replace(hour=12, minute=0)
    key = shift(p, start, balance=8)
    p.store.put("state", {**p.engine.state(), "hunger": 24})
    p.store.put("plan", {"id": "末班车", "status": "scheduled", "kind": "travel", "title": "回家",
                         "start": (start + timedelta(hours=8)).isoformat(),
                         "end": (start + timedelta(hours=9)).isoformat(), "route": {"legs": [{"fare": 3}]}})
    p.engine.advance(start + timedelta(hours=1))
    meal = p.store.get("plan", key)["shift_meal"]
    assert meal["cost"] == 5 and meal["end"][11:16] == "13:00"
    assert p.engine.wallet.account()["balance"] == 3
