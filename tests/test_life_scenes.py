"""模拟生活、同地点相遇、真实私聊与作息问候之间的边界。"""
import json
from datetime import timedelta

import pytest
from maiweave.core.models import PlanInput
from test_activity_connections import set_time
from test_greetings import prepare
from test_plugin import plugin


def answer(p, **fields):
    return {"success": True, "response": json.dumps(fields, ensure_ascii=False)}


def outcome(**fields):
    return dict({"activity": "绘画", "subject": "一幅画", "summary": "画完一幅画",
                 "details": {"结果": "画好了"}, "completed": True, "enjoyment": 2,
                 "importance": 4, "score_reason": "有一点新发现"}, **fields)


def memory(p, key, now, **fields):
    value = dict({"id": key, "session_id": "", "updated_at": now.isoformat(), "kind": "leisure",
                  "activity": "散步", "subject": "河边", "details": {}, "experience_id": "事件" + key,
                  "next_action": "改天看看河边的鸟", "completed": True}, **fields)
    with p.store.db:
        p.store.put("activity_memory", value)
    return value


def finish(p, start, title="画画", location="住处", session="", kind="leisure", **fields):
    set_time(p, start)
    end = start + timedelta(minutes=30)
    plan = p.engine.create_plan(PlanInput(title=title, kind=kind, location=location,
                                start=start.isoformat(), end=end.isoformat(), **fields), session, start)
    p.engine.advance(end)
    return p.store.get("plan", plan["id"]), end


async def test_imagined_contact_does_not_seed_tomorrow(plugin):
    p = plugin
    plan, end = finish(p, p.now().replace(hour=10))
    p.ctx.llm.generate.return_value = answer(p, **outcome(
        summary="画完小猫，拍照发给对方，然后刷手机等回复", details={"过程": "拍了张画", "感受": "正在等对方回消息"},
        next_action="顺便看手机等对方回消息", share_point="发了照片给对方", mood=2, stress=-1))
    await p.continuity.reflect(plan["id"], end)
    event = p.store.get("experience", plan["experience_id"])
    row, = p.store.all("activity_memory")
    assert "小猫" in event["summary"] and "拍了张画" in str(event["details"])
    assert not row["next_action"] and not event["share_point"]
    assert "对方" not in str([event, row, p.store.all("effect")])
    assert not p.store.all("share_receipt")


@pytest.mark.parametrize("mood,stress,hours", [(2, -1, 4), (-2, 1, 4), (4, 0, 48), (0, 3, 48), (-4, -1, 48)])
async def test_lasting_effect_and_repeated_reason(plugin, mood, stress, hours):
    p = plugin
    plan, end = finish(p, p.now().replace(hour=10))
    p.ctx.llm.generate.return_value = answer(p, **outcome(mood=mood, stress=stress, summary="颜料把纸染成了橘色"))
    await p.continuity.reflect(plan["id"], end)
    effect, = p.store.all("effect")
    assert p.engine.time(effect["expires_at"]) == end + timedelta(hours=hours)
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    p.ctx.llm.generate.return_value = answer(p, title="收拾画笔", kind="leisure", minutes=10, location="住处", motivation="收尾")
    await p.living.choose_activity(end)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert prompt.count("颜料把纸染成了橘色") == 1


async def test_continuations_fade_before_limit(plugin):
    p, now = plugin, plugin.now().replace(hour=10)
    old = now - timedelta(days=3)
    memory(p, "没画完", old, completed=False)
    memory(p, "临时工作", old, hourly_pay=22)
    memory(p, "指定日期", old, next_date=now.date().isoformat())
    memory(p, "普通旧事", old)
    memory(p, "新点子", now - timedelta(hours=20))
    memory(p, "旧的虚构联系", now, next_action="拿手机看对方有没有回消息")
    for n in range(12):
        memory(p, f"旧饭{n}", now - timedelta(hours=13), kind="meal")
    rows = p.continuity.open_continuations(now)
    assert {r["id"] for r in rows} == {"没画完", "临时工作", "指定日期", "新点子"}
    assert p.store.get("activity_memory", "旧饭1")["next_action"]


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_greeting_uses_real_situation_and_same_recipient_history(plugin, mode):
    p = plugin
    now = await prepare(p, "早安")
    p.config.proactive.mode = mode
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "hunger": 30, "sleep_debt": 3})
        for session, text in [("a", "我再眯两分钟"), ("b", "隔壁的招呼")]:
            p.store.put("share_receipt", {"id": session, "session": session, "greeting_kind": "早安",
                      "sent_at": (now-timedelta(days=1)).isoformat(), "sent_text": text})
    await p.living.choose_activity(now)
    start = now + timedelta(hours=2)
    p.engine.create_plan(PlanInput(title="去看画展", kind="leisure", start=start.isoformat(),
                                  end=(start+timedelta(hours=1)).isoformat()), "", now)
    result = await p.living.greetings.candidate("a", now, p.living.greetings.window(now))
    intent = result["intent"]
    assert intent.count("今天终于把那件事办好了") == 1 and "今天终于把那件事办好了" not in result["hint"]
    assert f"{now-timedelta(minutes=10):%m-%d %H:%M}" in intent
    assert "我再眯两分钟" in intent and "隔壁的招呼" not in intent
    assert "不聊天气" in result["hint"]
    p.living.world.cached_weather = lambda now: {"label": "小雪", "stale": False}
    fresh = await p.living.greetings.candidate("a", now, p.living.greetings.window(now))
    assert "眼下天气小雪" in fresh["hint"] and "不聊天气" not in fresh["hint"]
    p.living.world.cached_weather = lambda now: {"label": "大雾", "stale": True}
    stale = await p.living.greetings.candidate("a", now, p.living.greetings.window(now))
    assert "大雾" not in stale["hint"] and "不聊天气" in stale["hint"]
    assert "去看画展" in intent and "在被窝里醒醒神" not in intent


def dialogue(now, text, invite="下次要不要一起去河边看鸟？"):
    return [{"角色本人": False, "发言人ID": "guest", "时间": now.isoformat(), "内容": text},
            {"角色本人": True, "发言人ID": "bot", "时间": (now - timedelta(minutes=1)).isoformat(), "内容": invite}]


@pytest.mark.parametrize("kind,reply,closed", [
    ("private", "这个我暂时不太想去", True),
    ("private", "今天没空，下次再约", False),
    ("private", "河边在哪呀？", False),
    ("private", "刚吃完午饭", False),
    ("group", "这个我暂时不太想去", False)])
async def test_chat_closes_only_invitation_with_exact_local_evidence(plugin, kind, reply, closed):
    p, now = plugin, plugin.now()
    p.chat_context.kinds["a"] = kind
    old = now - timedelta(hours=2)
    invite = "想约对方一起去河边看鸟"
    memory(p, "邀请", old, next_action=invite, kind="social", completed=False)
    memory(p, "另一个人", old, next_action=invite, session_id="b")
    memory(p, "自己", old, next_action="在河边完成水彩画", completed=False)
    memory(p, "上班", old, next_action="邀请同事一起去河边布展", kind="work", hourly_pay=23)
    memory(p, "约明天", old, next_action=invite, next_date=old.date().isoformat())
    p.ctx.llm.generate.return_value = answer(p, closed_continuations=[
        {"continuation_id": k, "evidence": reply} for k in ("邀请", "另一个人", "自己", "上班")])
    await p.chat_schedule._apply_chat("a", now, dialogue(now, reply))
    assert p.ctx.llm.generate.await_count == 1
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert ("closed_continuations" in prompt) == closed
    assert "另一个人" not in prompt and "布展" not in prompt and "水彩画" not in prompt
    row = p.store.get("activity_memory", "邀请")
    assert row["next_action"] == ("" if closed else invite)
    assert not row["completed"]
    assert all(r["next_action"] for r in p.store.all("activity_memory") if r["id"] != "邀请")


async def test_no_closure_from_forged_evidence_old_offer_or_replaced_memory(plugin):
    p, now = plugin, plugin.now()
    p.chat_context.kinds["a"] = "private"
    old = now - timedelta(hours=2)
    invite = "想约对方一起去河边看鸟"
    row = memory(p, "一起", old, next_action=invite)
    p.ctx.llm.generate.return_value = answer(p, closed_continuations=[
        {"continuation_id": "一起", "evidence": "不想去河边"}, {"evidence": "算了"}])
    await p.chat_schedule._apply_chat("a", now, dialogue(now, "那就算了"))
    assert p.store.get("activity_memory", "一起") == row
    p.ctx.llm.generate.return_value = answer(p, closed_continuations=[{"continuation_id": "一起", "evidence": "算了"}])
    await p.chat_schedule._apply_chat("a", now, dialogue(old - timedelta(hours=1), "那就算了"))
    await p.chat_schedule._apply_chat("a", now, dialogue(now, "那就算了", "今晚看电影吗？"))
    assert p.store.get("activity_memory", "一起") == row
    new = memory(p, "一起", now, next_action="一起去看雪")
    p.continuity.close_continuation(row, "a", now)
    assert p.store.get("activity_memory", "一起") == new


@pytest.mark.parametrize("other_place,other_session,n_days,visible", [
    ("小书店", "", 2, True), ("街角花房", "", 1, False), ("小书店", "b", 1, False),
    ("小书店", "", 8, False), ("住处", "", 1, False)])
async def test_encounters_tied_to_real_place_time_and_chat(plugin, other_place, other_session, n_days, visible):
    p = plugin
    day = p.now().replace(hour=10)
    first, end = finish(p, day, "挑选明信片", "小书店")
    p.ctx.llm.generate.return_value = answer(p, **outcome(
        activity="逛店", summary="买到了明信片，店员在纸袋角落画了一只猫",
        details={"遇见的人": "围蓝围裙的店员", "互动": "她在纸袋角落画了一只猫"}))
    await p.continuity.reflect(first["id"], end)
    again, at = finish(p, day + timedelta(days=n_days), "挑了一本画册", other_place, other_session)
    p.ctx.llm.generate.return_value = answer(p, **outcome(
        activity="逛店", summary="我认出了纸袋上的小猫，店员又给它画上了一条鱼", related_encounter=1,
        details={"遇见的人": "围蓝围裙的店员", "互动": "这次她给小猫添了一条鱼"}))
    await p.continuity.reflect(again["id"], at)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert ("这里近七天遇到过" in prompt) == visible
    event = p.store.get("experience", again["experience_id"])
    assert event.get("previous_encounter_id") == (first["experience_id"] if visible else None)
    assert not p.store.all("profile") and not p.store.all("share_receipt")
    if other_place == "住处":
        assert "遇见的人" not in event["details"]
    if visible:
        with p.store.db:
            p.store.put("share_receipt", {"id": "原话", "session": "a", "sent_at": end.isoformat(),
                        "sent_text": "纸袋上趴着一只猫", "experience_id": first["experience_id"], "record_id": first["experience_id"],
                        "outcome": "实际已发送"})
        recipient = {"场景": "私聊", "有效亲密度": 3}
        event["importance"] = 8
        a, = p.living.share_candidates([event], "a", at, recipient)
        b, = p.living.share_candidates([event], "b", at, recipient)
        assert a["_previous"] == "纸袋上趴着一只猫" and "_previous" not in b


async def test_old_simulated_contact_hidden_without_rewriting_receipts_or_source(plugin):
    p = plugin
    start = p.now().replace(hour=10)
    plan, now = finish(p, start, "画小猫")
    event = p.store.get("experience", plan["experience_id"])
    event["summary"] = "画了一只猫，发给对方后等回复"
    event["importance"] = 8
    with p.store.db:
        p.store.put("experience", event)
        p.engine.affect(1, 0, event["summary"], now, plan_id=plan["id"])
        p.engine.add_effect("chat", "等对方回复时有点想念", -1, 0, now, 5, "a")
    memory(p, "旧事", now, next_action="顺便看手机等回复")
    assert not p.living.share_candidates([event], "a", now, {"场景": "私聊"})
    assert p.continuity.context("a", now)["effects"][0]["id"] == "chat"
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    p.ctx.llm.generate.return_value = answer(p, title="给画拍照留念", kind="leisure", minutes=10, location="住处", motivation="记录进度")
    await p.living.choose_activity(now)
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert event["summary"] not in prompt and "顺便看手机等回复" not in prompt
    assert p.engine.current(now)["title"] == "给画拍照留念"
    assert p.store.get("experience", event["id"]) == event
    assert event["id"] not in {r["id"] for r in p.diary.material(now.date(), now+timedelta(seconds=1))["经历"]}


async def test_genuinely_shared_topic_can_close_without_creating_new_plan(plugin):
    p, now = plugin, plugin.now()
    p.chat_context.kinds["a"] = "private"
    old = now-timedelta(hours=2)
    memory(p, "给朋友看", old, session_id="a", subject="小猫素描", next_action="下次和朋友分享小猫素描")
    p.ctx.llm.generate.return_value = answer(p, closed_continuations=[
        {"continuation_id": "给朋友看", "evidence": "我看到了"}])
    await p.chat_schedule._apply_chat("a", now, dialogue(now, "小猫素描我看到了，耳朵画得好可爱", "这是我画的小猫素描"))
    assert not p.store.get("activity_memory", "给朋友看")["next_action"]
    assert not p.store.all("thread")
    assert not p.store.all("plan")


@pytest.mark.parametrize("text,blocked", [
    ("给画拍了张照片", False), ("拍照留念，想给你看看", False), ("拿手机查公交", False),
    ("等同事确认表格", False), ("店员把照片递给了我", False), ("刷手机等对方回复", True),
    ("顺便看看他有没有回消息", True), ("把画拍照发给对方", True), ("给你发了一张照片", True),
    ("等她回消息", True), ("拿手机看对方有没有回消息", True)])
def test_simulation_boundary(text, blocked):
    from maiweave.life.scenes import imagined_contact
    assert imagined_contact(text) is blocked


@pytest.mark.parametrize("text,blocked", [
    ("她刚回了家，拿出书包", False), ("我刚把文档发给了财务", False), ("暂时没有新消息，安静吃饭", False),
    ("等面馆阿姨把面端来", False), ("把照片递给她看", False), ("看了看手机里的菜谱", False),
    ("把草图发给了对方", True), ("看手机有没有新消息", True), ("刷手机等小伙伴回消息", True),
    ("看看对方有没有发来消息", True), ("翻聊天框确认她是否回信", True), ("给对方拍完照后等回复", True),
])
def test_chat_status_and_ordinary_phone_use(text, blocked):
    from maiweave.life.scenes import imagined_contact
    assert imagined_contact(text) is blocked


async def test_previous_greeting_scoped_to_active_reply_and_recent_plans(plugin):
    p = plugin
    now = await prepare(p, "早安")
    p.config.proactive.mode = "自然交流"
    p.config.context.private_mode = 1
    p.chat_context.kinds["a"] = "private"
    with p.store.db:
        for i, text in enumerate(("我再眯一会儿", "今天打算去公园", "起床洗漱了", "最早的问候")):
            p.store.put("share_receipt", {"id": str(i), "session": "a", "greeting_kind": "早安",
                    "record_id": f"greeting:old{i}", "notice": True, "settled": True, "topic": "早安",
                    "created": (now-timedelta(days=i+1)).isoformat(), "outcome": "实际已发送",
                    "sent_at": (now-timedelta(days=i+1)).isoformat(), "sent_text": text})
    start = now + timedelta(hours=2)
    p.engine.create_plan(PlanInput(title="试着画一张速写", kind="leisure", start=start.isoformat(),
                         end=(start+timedelta(hours=1)).isoformat()), "", now)
    await p.living.choose_activity(now)
    task = "proactive:ilworkcn.maiweave:5678"
    p.ctx.maisaka.proactive.trigger.return_value = {"success": True, "task_id": task}
    await p.living.share(now)
    receipt, = [r for r in p.store.session_receipts("a") if r.get("greeting_hint")]
    hint = receipt["greeting_hint"]
    assert "最早的问候" not in hint and "画一张速写" not in hint and "略过起床" in hint
    trigger = {"item_type": "UserMessageItem", "parts": [{"type": "text", "text":
        f'<plugin_proactive_task id="{task}" plugin_id="ilworkcn.maiweave">'}]}
    tools = [{"function": {"name": name}} for name in ("reply", "stop", "wait", "schedule", "tool_search")]
    planner = await p.planner_context(session_id="a", items=[trigger], tool_definitions=tools)
    definitions = planner["modified_kwargs"]["tool_definitions"]
    assert [t["function"]["name"] for t in definitions] == ["reply", "stop", "wait"]
    await p.planner_receipt("a", [{"item_type": "FunctionCallItem", "tool_call": {"call_id": name, "func_name": name}}
                                   for name in ("tool_search", "reply", "schedule")])
    assert list(p.store.get("share_receipt", task)["calls"].values()) == ["reply"]
    assert not p.living.receipts.turn.get("a")
    prompt = p.chat_context.build("a", stage="回复")
    assert "起床洗漱了" in prompt and "我再眯一会儿" in prompt
    assert len(prompt) <= p.config.context.private_chars
    p.chat_context.proactive_turns.clear()
    assert "避免重复这些开场" not in p.chat_context.build("a", stage="回复")


async def test_ordinary_personal_invitation_not_a_world_task(plugin):
    p, now = plugin, plugin.now()
    p.chat_context.kinds["a"] = "private"
    old = now - timedelta(hours=2)
    memory(p, "邀约", old, next_action="邀请对方一起去河边看鸟")
    memory(p, "请教", old, next_action="问问店员河边看鸟的最佳时间")
    memory(p, "社团", old, next_action="邀请同事一起去河边看鸟")
    memory(p, "改天", old, next_action="问问上次那位同事周末想去哪")
    choices = p.chat_schedule.closure_candidates("a", list(reversed(dialogue(now, "河边我不太想去"))), now)
    assert set(choices) == {"邀约"}


async def test_legacy_phantom_details_never_reach_reply_or_diary(plugin):
    p, now = plugin, plugin.now().replace(hour=10)
    p.chat_context.kinds["a"] = "private"
    plan, end = finish(p, now, "刷手机等对方回复")
    event = p.store.get("experience", plan["experience_id"])
    memory(p, "旧", end, next_action="改天再去公园", completed=False, details={"结果": "看手机等对方回复"})
    p.now = lambda: end+timedelta(minutes=3)
    prompt = p.chat_context.build("a", text="上次散步后来怎么样？", stage="回复")
    assert "等对方回复" not in prompt
    from maiweave.life.diary import writing_material
    material = writing_material(p.diary.material(end.date(), p.now()))
    assert "等对方回复" not in str(material)
    assert p.store.get("experience", event["id"]) == event


async def test_non_contacts_visible_in_experiences_and_private_recall(plugin):
    p, now = plugin, plugin.now().replace(hour=10)
    plan, end = finish(p, now, "逛文具店", "文具店")
    p.ctx.llm.generate.return_value = answer(p, **outcome(
        summary="文具店员教我认纸张的纹理",
        details={"共同经历": "非真实聊天", "遇见的人": "穿蓝马甲的店员", "互动": "她教我摸纸纹"}))
    await p.continuity.reflect(plan["id"], end)
    event = p.store.get("experience", plan["experience_id"])
    assert "共同经历" not in event["details"]
    with p.store.db:
        for i in range(15):
            p.store.put("experience", {**event, "id": f"替代{i}", "summary": "散步",
                        "occurred_at": (end+timedelta(minutes=i+1)).isoformat(), "details": {}})
        p.store.put("experience", {**event, "id": "私聊", "session_id": "b", "summary": "其他私聊的小秘密"})
    p.now = lambda: end+timedelta(hours=1)
    p.chat_context.kinds["a"] = "private"
    prompt = p.chat_context.build("a", text="那位穿蓝马甲的店员后来怎么样？", stage="回复")
    assert "她教我摸纸纹" in prompt and "小秘密" not in prompt
    assert len(prompt) <= p.config.context.private_chars
    p.chat_context.kinds["group"] = "group"
    group = p.chat_context.build("group", text="那位穿蓝马甲的店员后来怎么样？", stage="回复")
    assert "小秘密" not in group and len(group) <= p.config.context.group_chars


@pytest.mark.parametrize("kind", ["问候", "分享"])
async def test_direct_message_only_skips_its_own_second_injection(plugin, kind):
    p = plugin
    now = await prepare(p, "早安")
    p.config.proactive.mode = "主动表达"
    from maiweave.integrations.share_receipts import GREETING_STYLE, SHARE_STYLE
    style = GREETING_STYLE if kind == "问候" else SHARE_STYLE
    args = dict(session_id="a", request_type="plugin.replyer", reply_tool_args={}, extra_prompt=style)
    assert "modified_kwargs" not in await p.reply_context(**args)
    other = await p.reply_context(**{**args, "extra_prompt": "写一段朋友间的问候"})
    assert "此刻的生活" in other["modified_kwargs"]["extra_prompt"]
    normal = await p.reply_context(**{**args, "request_type": "maisaka.replyer"})
    assert "此刻的生活" in normal["modified_kwargs"]["extra_prompt"]


async def test_repeat_transaction_is_not_a_sequel(plugin):
    p = plugin
    day = p.now().replace(hour=10)
    scene = {"遇见的人": "店员", "互动": "店员收钱并递来小票"}
    for i in range(2):
        plan, end = finish(p, day + timedelta(days=i), "挑选明信片", "街角书店")
        p.ctx.llm.generate.return_value = answer(p, **outcome(
            summary="买了一张明信片", details=scene, related_encounter=i))
        await p.continuity.reflect(plan["id"], end)
    event = p.store.get("experience", plan["experience_id"])
    assert "previous_encounter_id" not in event and "互动" not in event["details"]


async def test_keep_valid_half_of_plan_and_only_simulated_fields(plugin):
    p, now = plugin, plugin.now().replace(hour=15)
    p.config.life.autonomous = True
    p.config.life.schedule_enabled = False
    set_time(p, now)
    p.ctx.llm.generate.return_value = answer(p, title="把小猫素描画完，发给对方", kind="leisure", location="住处",
                                            minutes=20, motivation="想画猫，顺便等对方回复")
    await p.living.choose_activity(now)
    assert p.ctx.llm.generate.await_count == 1
    plan = p.engine.current(now)
    assert plan["title"] == "把小猫素描画完" and "等对方回复" not in plan["motivation"]
    end = p.engine.time(plan["end"])
    p.engine.advance(end)
    p.ctx.llm.generate.return_value = answer(p, **outcome(
        activity="画画，发给对方", subject="小猫，刷手机等回复", score_reason="发给对方，很想听回应",
        importance=9, next_action="看看对方有没有发来消息", hourly_pay=12))
    await p.continuity.reflect(plan["id"], end)
    event, = p.store.all("experience")
    assert "发给对方" not in event["score_reason"] and event["importance"] < 7
    only, = p.store.all("activity_memory")
    assert only["activity"] == "画画" and only["subject"] == "小猫"
    assert not only["next_action"] and not only["hourly_pay"]
