"""分享后的追问要跟着用户的原话，登记一次就够了。"""

from datetime import timedelta

import pytest

from test_person_presence import message
from test_plugin import plugin
from test_life_scenes import answer, finish, outcome
from test_activity_connections import set_time
from test_proactive_modes import prepare
from test_life_followups import shift


def sent(plugin, rid="film", **extra):
    now = plugin.now() - timedelta(minutes=1)
    with plugin.store.db:
        plugin.store.put("share_receipt", {
            "id": rid, "session": "private", "sent_at": now.isoformat(),
            "created": now.isoformat(), "outcome": "实际已发送", "topic": "周末看了部电影",
            "expectation": "随手分享", **extra,
        })


async def followups(plugin):
    tool = {"function": {"name": "maiweave_share_followup", "parameters": {"properties": {"receipt_id": {"type": "string"}}}}}
    context = await plugin.planner_context(session_id="private", items=[], tool_definitions=[tool])
    return context["modified_kwargs"]["tool_definitions"]


@pytest.mark.parametrize("budget", [1200, 4800])
async def test_casual_followup_is_finished_after_one_record(plugin, budget):
    plugin.config.proactive.enabled = True
    plugin.config.context.private_chars = budget
    plugin.config.life.schedule_enabled = False
    sent(plugin, "earlier", topic="去河边走了一圈", sent_at=(plugin.now() - timedelta(hours=1)).isoformat())
    sent(plugin, sent_text="今天看的电影" * 100)
    await plugin.management_message(message("private", "看的什么电影"))
    assert await followups(plugin)
    async def record(summary):
        result = await plugin.share_followup("film", summary, "answered", "接上话", stream_id="private", user_id="u")
        assert result["success"]
        return result["content"]
    first = await record("问片名")
    assert not await followups(plugin)
    assert await record("换个说法再问片名") == first
    other = await plugin.share_followup("earlier", "不能挂到另一条", "answered", stream_id="private", user_id="u")
    assert "直接接着聊" in other["content"]["下一步"]
    assert "response" not in plugin.store.get("share_receipt", "earlier")
    assert plugin.store.get("share_receipt", "film")["response"] == "问片名"
    assert plugin.store.count("emotion") == 0
    await plugin.management_message(message("private", "你喜欢哪一段？"))
    assert await followups(plugin)
    await record("问喜欢的部分")
    assert plugin.store.get("share_receipt", "film")["response_text"] == "你喜欢哪一段？"


@pytest.mark.parametrize("order", ["received_at", "timestamp"])
async def test_late_sticker_cannot_replace_newer_private_question(plugin, order):
    plugin.config.proactive.enabled = True
    plugin.config.life.schedule_enabled = False
    sent(plugin)
    now = plugin.now()
    def item(text, seconds, **extra):
        at = now + timedelta(seconds=seconds)
        return {**message("private", text), order: at.isoformat() if order == "received_at" else str(at.timestamp()), **extra}
    await plugin.management_message(item("看的什么电影", 0))
    await plugin.management_message(item("[表情包：挥手]", -4, is_emoji=True))
    assert plugin.chat_context.messages["private"] == "看的什么电影"
    result = await plugin.share_followup("film", "问片名", "answered", stream_id="private", user_id="u")
    assert result["success"]
    assert plugin.store.get("share_receipt", "film")["response_text"] == "看的什么电影"
    await plugin.management_message(item("[表情包：点头]", 5, is_emoji=True))
    assert plugin.chat_context.messages["private"] == "[表情包：点头]"


@pytest.mark.parametrize("activity,kind,name", [
    ("看电影", "电影", "山里的风"), ("听歌", "专辑", "周末车票"), ("读书", "散文集", "河畔笔记"),
])
async def test_planned_title_survives_generic_outcome(plugin, activity, kind, name):
    p = plugin
    now = p.now().replace(hour=15, minute=0)
    set_time(p, now)
    p.config.life.schedule_enabled = False
    p.config.life.autonomous = True
    p.ctx.llm.generate.return_value = answer(p, kind="leisure", title=f"{activity}，选了{kind}《{name}》",
                                           minutes=25, location="住处", motivation="周末有空")
    await p.living.choose_activity(now)
    plan = p.engine.current(now)
    at = p.engine.time(plan["end"])
    p.engine.advance(at)
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity=activity, subject="", summary=f"喜欢这部{kind}的节奏"))
    record = await p.continuity.reflect(plan["id"], at)
    assert record["subject"] == name
    assert p.store.get("plan", plan["id"])["subject"] == name
    assert p.store.get("experience", record["experience_id"])["details"]["作品"] == name
    assert p.ctx.llm.generate.await_count == 2


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_title_is_available_to_both_sharing_modes(plugin, monkeypatch, mode):
    p = plugin
    now = prepare(p, monkeypatch)
    set_time(p, now)
    p.config.proactive.mode = mode
    for event in p.store.all("experience"):
        p.store.put("experience", {**event, "summary": "午后看电影", "details": {"作品": "山里的风"},
                                   "share_point": "看着窗外那排树就想起了回家的路"})
    await p.living.share(now)
    target = p.ctx.maisaka.proactive.trigger if mode == "自然交流" else p.ctx.maisaka.reply.generate
    assert "山里的风" in target.await_args.args[1]
    row, = p.store.session_receipts("chat-a")
    assert row["share_subject"] == "山里的风"
    if mode == "自然交流":
        p.living.receipts.turn["chat-a"] = row["id"]
        p.living.receipts.observe("chat-a", [{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "call_id": "c"}}])
        p.chat_context.proactive_turns.add("chat-a")
        assert "山里的风" in p.chat_context.build("chat-a", stage="回复")


@pytest.mark.parametrize("stage", ["Planner", "回复"])
async def test_asked_title_follows_the_shared_film_not_a_later_activity(plugin, stage):
    p = plugin
    p.config.proactive.enabled = True
    p.config.life.schedule_enabled = False
    p.config.context.private_chars = 1200
    now = p.now()
    sent(p, "shared", share_subject="山里的风", share_activity="看电影", sent_text="挺喜欢这部电影的节奏")
    sent(p, "new", topic="听了一张专辑", share_subject="雨天出门", sent_at=(now - timedelta(seconds=5)).isoformat())
    sent(p, "elsewhere", session="other", share_subject="另一部电影")
    await p.management_message(message("private", "看的什么电影"))
    text = p.chat_context.build("private", text="看的什么电影", stage=stage)
    assert "山里的风" in text and "另一部电影" not in text and len(text) <= 1200
    assert "山里的风" not in p.chat_context.build("other", text="看的什么电影", stage=stage)


@pytest.mark.parametrize("stage", ["Planner", "回复"])
async def test_exact_receipt_wins_when_two_films_were_shared(plugin, stage):
    p = plugin
    p.config.proactive.enabled = True
    p.config.life.schedule_enabled = False
    p.config.context.private_mode = 1
    p.config.context.private_chars = 1200
    sent(p, "first", share_subject="山里的风", share_activity="看电影", sent_text="挺喜欢这部电影的配乐")
    sent(p, "later", share_subject="另一部电影", sent_at=(p.now() - timedelta(seconds=5)).isoformat())
    question = "前面提到配乐的那部电影叫什么？"
    await p.management_message(message("private", question))
    p.living.receipts.respond("first", "private", "u", "追问第一部电影", "answered", p.now())
    text = p.chat_context.build("private", text=question, stage=stage)
    assert "山里的风" in text and "另一部电影" not in text and len(text) <= 1200


@pytest.mark.parametrize("title", ["随便翻翻电影列表", "比较《山里的风》和《雨天出门》", "收拾桌面，晚点看《山里的风》"])
async def test_title_is_not_guessed_for_other_activities(plugin, title):
    plan, end = finish(plugin, plugin.now(), title)
    plugin.ctx.llm.generate.return_value = answer(plugin, **outcome(activity="整理", subject="", summary="做了些整理"))
    row = await plugin.continuity.reflect(plan["id"], end)
    assert not row["subject"] and "作品" not in plugin.store.get("experience", row["experience_id"])["details"]


@pytest.mark.parametrize("place,session,days,returns", [
    ("书店", "", 2, True), ("另一家书店", "", 2, True), ("书店", "别的聊天", 2, True),
    ("书店", "", 8, True), ("书店", "", 2, False),
])
async def test_shift_knows_local_faces_without_inventing_an_encounter(plugin, place, session, days, returns):
    p = plugin
    start = p.now().replace(hour=10)
    first, end = finish(p, start, title="给读者包书", location=place, session=session, kind="work")
    person = "背帆布袋的读者"
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity="包书", subject="诗集",
        summary="读者选了一张蓝色包装纸", details={"遇见的人": person, "互动": "她选了蓝纸，我用细绳包好诗集"}))
    await p.continuity.reflect(first["id"], end)
    at = start + timedelta(days=days)
    job = shift(p, at, hours=1)
    p.engine.advance(at + timedelta(minutes=1))
    new = f"{person}把蓝纸折成了书签，带来给我看" if returns else "独自整理完了书架"
    p.ctx.llm.generate.return_value = answer(p, task="整理新书", detail="码齐了两排书", situation="日常",
                                          minutes=20, resolution=new)
    await p.continuity.start_shift(p.store.get("plan", job), at + timedelta(minutes=1))
    visible = place == "书店" and not session and days <= 7
    assert (person in p.ctx.llm.generate.call_args.args[0]) == visible
    at += timedelta(hours=1)
    p.engine.advance(at)
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity="整理新书", subject="书架", summary=new,
        details={"遇见的人": person, "互动": "她让我看蓝色书签，我问了折法"}, related_encounter=1))
    row = await p.continuity.reflect(job, at)
    result = p.store.get("experience", row["experience_id"])
    assert result.get("previous_encounter_id") == (first["experience_id"] if visible and returns else None)
    if not returns:
        assert "互动" not in result["details"]
    assert p.ctx.llm.generate.await_count == 3
    assert not p.store.all("profile")
