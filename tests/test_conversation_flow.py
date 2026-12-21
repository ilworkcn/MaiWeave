"""只从本人说过的话和还没做完的事情中找话题，照常使用原来的交流机会。"""
from datetime import timedelta

import pytest

from maiweave.core.models import PrivateMoment
from test_person_presence import message
from test_personal_turn import private
from test_plugin import plugin
from test_life_scenes import answer


def pending_reply(p, row):
    p.chat_context.kinds["chat-a"] = "private"
    p.living.receipts.turn["chat-a"] = row["id"]
    p.living.receipts.observe("chat-a", [{"item_type": "FunctionCallItem",
        "tool_call": {"func_name": "reply", "call_id": "test"}}])
    p.chat_context.proactive_turns.add("chat-a")
    return p.chat_context.build("chat-a", stage="回复")


def prompt(p, mode):
    mode_fn = p.ctx.maisaka.proactive.trigger if mode == "自然交流" else p.ctx.maisaka.reply.generate
    assert mode_fn.await_count == 1
    return mode_fn.await_args.args[1]


def configure(p, monkeypatch, mode):
    now = private(p, monkeypatch)
    p.now = lambda: now
    p.config.proactive.mode = mode
    p.config.context.private_chars = 1200
    p.ctx.llm.generate.side_effect = None
    p.ctx.llm.generate.return_value = answer(p, send=True, reason="还想和她聊一会儿")
    p.ctx.maisaka.proactive.trigger.return_value = {"success": True, "task_id": "proactive:ilworkcn.maiweave:5678"}
    return now


def make_choice(p, now):
    e = dict(id="page", plan_id="", occurred_at=(now - timedelta(minutes=45)).isoformat(), source="simulated",
             importance=6, session_id="", revision=2, summary="试着用纸板折了个书签", score_reason="两种图案拿不定主意",
             details={"待选": "月牙还是白帆"}, share_point="准备给书签画个小图案", next_action="画好书签")
    with p.store.db:
        p.store.put("experience", e)
        p.store.put("activity_memory", dict(id="paper", session_id="", subject="书签", activity="手工",
                    experience_id="page", updated_at=e["occurred_at"], next_action=e["next_action"],
                    kind="leisure", completed=False, details=e["details"]))
    return e


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
@pytest.mark.parametrize("phase", ["等选择", "已完成", "接着做了", "对方已经选了"])
async def test_real_choice_only_when_open(plugin, monkeypatch, mode, phase):
    p = plugin
    now = configure(p, monkeypatch, mode)
    make_choice(p, now)
    if phase != "等选择":
        change = {"已完成": {"completed": True}, "接着做了": {"experience_id": "later"},
                  "对方已经选了": {"next_action": ""}}[phase]
        p.store.put("activity_memory", {**p.store.get("activity_memory", "paper"), **change})
        p.ctx.llm.generate.return_value = answer(p, send=True, reason="书签", expectation="想听回应")
    await p.living.share(now)
    row, = p.store.session_receipts("chat-a")
    assert p.ctx.llm.generate.await_count == 1
    assert len(p.ctx.llm.generate.await_args.args[0]) <= 1200
    prompts = [p.ctx.llm.generate.await_args.args[0], prompt(p, mode)]
    if mode == "自然交流":
        prompts.append(pending_reply(p, row))
        assert len(prompts[-1]) <= 1200
    assert all(("月牙还是白帆" in s) == (phase == "等选择") for s in prompts)
    assert row["expectation"] == ("想听回应" if phase == "等选择" else "随手分享")
    assert not row.get("playful") and not p.store.all("thread")


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_choice_closed_during_selection_is_not_offered(plugin, monkeypatch, mode):
    p = plugin
    now = configure(p, monkeypatch, mode)
    make_choice(p, now)

    async def finish(*args, **kwargs):
        p.store.put("activity_memory", {**p.store.get("activity_memory", "paper"), "completed": True})
        return answer(p, send=True, reason="惦记这张书签", expectation="想听回应")

    p.ctx.llm.generate.side_effect = finish
    await p.living.share(now)
    row, = p.store.session_receipts("chat-a")
    assert row["expectation"] == "随手分享"
    assert "月牙还是白帆" not in prompt(p, mode)
    if mode == "自然交流":
        assert "月牙还是白帆" not in pending_reply(p, row)


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_share_recalls_the_right_shared_moment_without_copying_it_to_the_world(plugin, monkeypatch, mode):
    p = plugin
    now = configure(p, monkeypatch, mode)
    e = make_choice(p, now)
    p.store.put("experience", {**e, "details": {}, "summary": "今天用海盐苏打的包装纸做了书签"})
    for session, user, name in (("chat-a", "alice", "小帆船"), ("chat-b", "alice", "红螃蟹"), ("chat-a", "bob", "紫章鱼")):
        messages = [{"角色本人": False, "时间": (now-timedelta(days=1)).isoformat(),
                     "发言人ID": user, "内容": "海盐苏打的盒子叫它" + name},
                    {"角色本人": True, "时间": (now-timedelta(hours=23)).isoformat(),
                     "发言人ID": "bot", "内容": "好呀，海盐苏打盒子有名字了"}]
        p.chat_schedule.save_moments([PrivateMoment(kind="共同经历", title="一起把海盐苏打盒子叫作" + name,
                                     index=1, reply_index=2, keywords=["海盐苏打"])], messages, session, user, [], now)
    await p.living.share(now)
    row, = p.store.session_receipts("chat-a")
    prompts = [p.ctx.llm.generate.await_args.args[0], prompt(p, mode)]
    if mode == "自然交流":
        prompts.append(pending_reply(p, row))
    for s in prompts:
        assert "小帆船" in s and "红螃蟹" not in s and "紫章鱼" not in s
    p.chat_context.kinds["chat-a"] = "group"
    assert "小帆船" not in p.chat_context.share_story(row, "chat-a", now)
    p.chat_context.kinds["chat-a"] = "private"
    p.chat_context.speakers["chat-a"] = "bob"
    assert "小帆船" not in p.chat_context.share_story(row, "chat-a", now)
    assert "小帆船" not in str(p.store.get("experience", "page"))
    assert not p.living.share_candidates([e], "chat-a", now, {"场景": "群聊"}, user="alice")[0].get("_together")
    assert "小帆船" not in str(p.store.recent_life(""))


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_finished_piece_recalls_choice_only_in_original_chat(plugin, monkeypatch, mode):
    p = plugin
    now = configure(p, monkeypatch, mode)
    e = make_choice(p, now)
    earlier = (now - timedelta(days=2)).isoformat()
    p.store.put("experience", {**e, "occurred_at": earlier})
    p.store.put("activity_memory", {**p.store.get("activity_memory", "paper"), "completed": True})
    previous = dict(id="vote", record_id="page", experience_id="page", session="chat-a",
                    sent_at=earlier, created=earlier, sent_text="月牙还是白帆？", outcome="实际已发送",
                    settled=True, followup="answered", response_user="alice", response_text="我选白帆，明天要出差")
    p.store.put("share_receipt", previous)
    p.store.put("plan", {"id": "craft", "kind": "leisure", "subject": "纸板书签",
                         "continuation_experience_id": "page", "status": "completed",
                         "session_id": "", "start": earlier, "end": e["occurred_at"]})
    finished = {**e, "id": "done", "plan_id": "craft", "summary": "画好书签", "details": {},
                "share_point": "最后画了月牙", "next_action": ""}
    p.store.put("experience", finished)
    await p.living.share(now)
    row, = [r for r in p.store.session_receipts("chat-a") if r["id"] != "vote"]
    prompts = [prompt(p, mode)]
    if mode == "自然交流":
        prompts.append(pending_reply(p, row))
    assert all("选了「白帆」" in s and "最后画了月牙" in s and "出差" not in s for s in prompts)
    assert not p.living.receipts.previous_choice("chat-b", "alice", previous)
    assert not p.living.receipts.previous_choice("chat-a", "bob", previous)
    assert not p.living.receipts.previous_choice("chat-a", "alice", {**previous, "response_text": "我选烤苹果"})
    assert "白帆" not in str(p.store.get("experience", "done"))


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_unanswered_joke_allows_a_sincere_share(plugin, monkeypatch, mode):
    p = plugin
    now = configure(p, monkeypatch, mode)
    e = make_choice(p, now)
    p.store.put("experience", {**e, "details": {}})
    p.store.put("share_receipt", dict(id="before", record_id="before", session="chat-a",
        sent_at=(now-timedelta(hours=5)).isoformat(), created=(now-timedelta(hours=5)).isoformat(),
        playful=True, sent_text="上次讲了个笑话", outcome="实际已发送", settled=True))
    p.ctx.llm.generate.return_value = answer(p, send=True, playful=True, reason="想分享")
    await p.living.share(now)
    row, = [r for r in p.store.session_receipts("chat-a") if r["id"] != "before"]
    assert not row.get("playful") and "playful=true" not in p.ctx.llm.generate.await_args.args[0]
    assert "直说在意" in prompt(p, mode)
    if mode == "自然交流":
        assert "直说在意" in pending_reply(p, row)


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_checkin_uses_previous_words_and_keeps_them_private(plugin, monkeypatch, mode):
    p = plugin
    now = configure(p, monkeypatch, mode)
    p.now = lambda: now - timedelta(hours=20)
    await p.management_message(message("chat-a", "昨晚上三点睡的", "alice"))
    p.chat_schedule.mark("chat-a", now - timedelta(hours=3), "alice")
    p.now = lambda: now
    await p.living.share(now)
    row, = p.store.session_receipts("chat-a")
    assert row["personal"] == "问近况" and row["checkin_user"] == "alice"
    assert "三点睡" in prompt(p, mode) and "三点睡" not in str(row)
    assert p.ctx.llm.generate.await_count == int(mode == "主动表达")
    if mode == "自然交流":
        assert "三点睡" in pending_reply(p, row)
        p.chat_context.proactive_turns.clear()
    assert not p.store.all("thread")
    p.store.put("share_receipt", {**row, "sent_text": "昨晚睡得还好吗？", "sent_at": now.isoformat(), "outcome": "实际已发送"})
    p.now = lambda: now + timedelta(minutes=30)
    p.chat_context.kinds["chat-a"] = "private"
    await p.management_message(message("chat-a", "一般", "alice"))
    context = p.chat_context.build("chat-a", stage="回复")
    assert "三点睡" in context and "顺着那个场面" in context and "真好奇再问" not in context
    assert "三点睡" not in p.chat_context.build("chat-a", stage="Planner")
    await p.management_message(message("chat-a", "刚才开会差点睡着了", "alice"))
    assert "刚才问起的近况" in p.chat_context.build("chat-a", stage="回复")
    for text in ("我刚吃完晚饭", "你怎么还没睡？", "电影一般", "我先去忙了", "我睡觉了"):
        await p.management_message(message("chat-a", text, "alice"))
        assert "刚才问起的近况" not in p.chat_context.build("chat-a", stage="回复")
    p.chat_context.kinds["chat-a"] = "group"
    assert "三点睡" not in p.chat_context.build("chat-a", stage="回复")
    p.chat_context.kinds["chat-a"] = "private"
    p.chat_context.speakers["chat-a"] = "bob"
    assert "三点睡" not in p.chat_context.build("chat-a", stage="回复")
    assert not p.presence.private_hint("chat-b", "alice", now)
    assert not p.presence.private_hint("chat-a", "alice", now + timedelta(hours=16), before=now)
    p.store.put("profile", {**p.store.get("profile", "me"), "intimacy": 1})
    assert not p.presence.private_hint("chat-a", "alice", now)


def test_recent_evening_across_midnight_uses_time_gap(plugin):
    from maiweave.life.scenes import story_age
    at = plugin.now().replace(hour=0, minute=10)
    gap = story_age(at, at - timedelta(minutes=25))
    assert "25分钟前" in gap and "昨天" not in gap


@pytest.mark.parametrize("case", ["群聊", "命令", "不想再聊", "换人", "图片", "对方的话", "普通关系", "禁用", "假设"])
async def test_checkin_exclusions(plugin, monkeypatch, case):
    p = plugin
    now = configure(p, monkeypatch, "自然交流")
    p.now = lambda: now - timedelta(hours=4)
    text = {"命令": "/我昨晚失眠了", "对方的话": "你昨晚失眠了吗", "假设": "如果我失眠了呢"}.get(case, "我昨晚失眠了")
    item = message("chat-a", text, "bob" if case == "换人" else "alice")
    if case == "群聊":
        item["message_info"]["group_info"] = {"group_id": "chat-a"}
    if case == "图片":
        item["is_picture"] = True
    if case == "普通关系":
        p.store.put("profile", {**p.store.get("profile", "me"), "intimacy": 1})
    if case == "禁用":
        p.config.context.people = False
    await p.management_message(item)
    if case == "不想再聊":
        await p.management_message(message("chat-a", "这件事别再问了", "alice"))
    assert not p.presence.private_hint("chat-a", "alice", now)


@pytest.mark.parametrize("text,opened", [("哈哈哈，我才忙完", True), ("中午吃多了", True),
                                         ("我先去忙了", False), ("晚安", False), ("我准备去睡了", False),
                                         ("今天忘了跟朋友说晚安", True), ("好", False)])
def test_close_private_reply_does_not_end_a_chat_for_a_routine(plugin, monkeypatch, text, opened):
    p = plugin
    configure(p, monkeypatch, "自然交流")
    p.chat_context.kinds["chat-a"] = "private"
    p.chat_context.speakers["chat-a"] = "alice"
    p.chat_context.messages["chat-a"] = text
    reply = p.chat_context.build("chat-a", text=text, stage="回复")
    assert ("顺着聊" in reply) == opened
    assert "顺着聊" not in p.chat_context.build("chat-a", text=text)
    assert "顺着聊" not in p.chat_context.build("chat-a", text=text, stage="回复", chatting=False)
