"""生活圈以经历为准，复用活动回顾、分享回执和原有清理规则。"""

from datetime import timedelta

import pytest

from maiweave.life import circle
from test_activity_connections import set_time
from test_life_scenes import answer, finish, outcome
from test_plugin import plugin
from test_proactive_modes import prepare


async def visit(p, start, action, *, who="牵着年糕的阿姨", place="河畔公园", session="", related=0,
                change="", kind="leisure", **extra):
    plan, end = finish(p, start, "散步" if kind == "leisure" else "协作", place, session, kind)
    p.ctx.llm.generate.return_value = answer(p, **outcome(
        activity="见面", subject="年糕", summary=action, related_encounter=related,
        details={"遇见的人": who, "互动": action, "相处变化": change}, **extra))
    await p.continuity.reflect(plan["id"], end)
    return p.store.get("experience", plan["experience_id"])


async def test_meet_recognise_and_recall_after_a_week(plugin):
    p, at = plugin, plugin.now().replace(hour=9)
    place = p.spatial.save_place("河畔公园", True, "")
    first = await visit(p, at, "她教我叫小狗的名字")
    assert not p.life_map([])["circle"]
    day = at + timedelta(days=1)
    next_meet = await visit(p, day, "她让我试着叫年糕，年糕摇了摇尾巴", related=1, change="变成朋友")
    assert next_meet["circle_id"] == first["id"] and next_meet["circle_role"] == "熟面孔"
    assert "相处变化" not in next_meet["details"]
    p.spatial.save_place("湖滨公园", True, "", place["id"])
    day += timedelta(days=15)
    last = await visit(p, day, "她带来了网球，约好周末一起遛狗", place="湖滨公园", related=1,
                       change="约好周末一起遛狗", mood=2, stress=-1)
    assert "摇了摇尾巴" in p.ctx.llm.generate.call_args.args[0]
    assert last["circle_id"] == first["id"] and last["previous_encounter_id"] == next_meet["id"]
    assert last["circle_role"] == "熟人"
    p.now = lambda: day + timedelta(hours=1)
    card, = p.life_map([])["circle"]
    assert card["place"] == "湖滨公园" and card["place_id"] == place["id"]
    assert [v["text"] for v in card["visits"]] == [r["details"]["互动"] for r in (last, next_meet, first)]
    assert p.ctx.llm.generate.await_count == 3
    assert not p.store.all("profile") and not p.store.all("relationship") and not p.store.all("share_receipt")
    assert len([r for r in p.store.all("effect") if r.get("plan_id") == last["plan_id"]]) <= 1
    assert not circle.circle_cards(p.store, day + timedelta(days=91), [place])


@pytest.mark.parametrize("who", ["同事", "新同事", "一位店员", "同学", "老板", "路人", "一名顾客"])
async def test_a_job_title_does_not_identify_a_person(plugin, who):
    p, at = plugin, plugin.now().replace(hour=9)
    await visit(p, at, "借了一支笔", who=who)
    nxt = await visit(p, at + timedelta(days=1), "递来了一把伞", who=who, related=1)
    assert "circle_id" not in nxt and "previous_encounter_id" not in nxt


async def test_only_evidenced_friend_is_recognised_without_prior_visit(plugin):
    p, at = plugin, plugin.now().replace(hour=9)
    p.config.life.background = "每周和发小南瓜去看鸟"
    friend = await visit(p, at, "一起找到了两只䴙䴘", who="发小南瓜")
    assert friend["circle_role"] == "朋友"
    p.config.life.background = "我和好友知秋经常交流画画心得"
    by_name = await visit(p, at + timedelta(hours=1), "知秋给我看了新速写，聊起未来的展览", who="知秋")
    assert by_name["circle_role"] == "朋友"
    await visit(p, at + timedelta(hours=2), "知秋在附近写生", who="知秋", related=0)
    assert sum(r["name"] == "知秋" for r in circle.circle_cards(p.store, at + timedelta(hours=3), [])) == 1
    unknown = await visit(p, at + timedelta(days=1), "一起吃早餐", who="朋友长安")
    assert "circle_role" not in unknown
    p.anniversaries.save_profile("小禾", "a", "reader")
    for n, name in enumerate(("男朋友小田", "同事小禾", "聊天对象"), 2):
        event = await visit(p, at + timedelta(days=n), "遇见了熟人", who=name)
        assert "遇见的人" not in event["details"] and "circle_id" not in event


async def test_job_and_place_identity_do_not_follow_a_change_of_employer(plugin):
    p, at = plugin, plugin.now().replace(hour=10)
    place = p.spatial.save_place("小楼", False, "")
    p.config.life.occupation = "自由译者"
    await visit(p, at, "她把稿纸折成了船", who="编辑小北", place="小楼", kind="work")
    plan = {"location": "小楼", "session_id": "", "start": (at + timedelta(days=1)).isoformat()}
    assert p.continuity.people_here(plan)
    p.config.life.occupation = "博士研究生"
    assert not p.continuity.people_here(plan)
    p.config.life.occupation = "自由译者"
    p.spatial.save_place("老楼", False, "", place["id"])
    p.spatial.save_place("小楼", False, "")
    assert not p.continuity.people_here(plan)
    assert p.continuity.people_here({**plan, "location": "老楼"})


def met(p, key, at, name, text, *, root="", location="图书馆", session=""):
    row = dict(id=key, session_id=session, source="simulated", occurred_at=at.isoformat(), summary=text,
               details={"遇见的人": name, "地点": location, "互动": text}, importance=3, revision=2, history=[], evidence="角色活动")
    if root:
        row.update(circle_id=root, circle_role="熟面孔", previous_encounter_id=root)
    with p.store.db:
        p.store.put("experience", row)
    return row


def receipt(p, at, event, text, chat="a", user="reader", **extra):
    with p.store.db:
        p.store.put("share_receipt", dict({"id": "消息"+event["id"], "session": chat, "created": at.isoformat(),
            "experience_id": event["id"], "circle_peer": user, "circle_id": circle.identity(event), "topic": "小事",
            "sent_at": at.isoformat(), "outcome": "实际已发送", "sent_text": text}, **extra))


@pytest.mark.parametrize("stage", ["回复", "Planner"])
def test_follow_person_by_delivered_words_or_explicit_place_not_recency(plugin, stage):
    p, at = plugin, plugin.now()
    p.config.proactive.enabled = True
    p.config.context.private_chars = 1200
    p.chat_context.kinds.update(a="private", b="private", group="group")
    p.chat_context.speakers.update(a="reader", b="reader", group="reader")
    first = met(p, "first", at-timedelta(days=15), "馆员小舟", "教我找手抄本")
    receipt(p, at-timedelta(hours=1), first, "图书馆的馆员小舟教我找手抄本")
    met(p, "again", at-timedelta(minutes=15), "馆员小舟", "带我看到了蓝皮本", root="first")
    met(p, "other", at-timedelta(minutes=2), "馆员小舟", "送来一张水彩画", location="社区书屋")
    met(p, "secret", at-timedelta(minutes=1), "馆员小舟", "私密资料", session="b")
    def ask(s, text):
        result = p.chat_context.build(s, text=text, stage=stage)
        assert len(result) <= (p.config.context.group_chars if s == "group" else 1200)
        return result
    for question in ("那位馆员后来怎么样了？", "小舟呢？", "后来她呢？"):
        reply = ask("a", question)
        assert "蓝皮本" in reply and "手抄本" in reply and "水彩画" not in reply and "私密资料" not in reply
    reply = ask("a", "社区书屋的小舟呢？")
    assert "水彩画" in reply and "蓝皮本" not in reply and "手抄本" not in reply
    for session in ("b", "group"):
        assert "身边的人" not in ask(session, "后来她呢？")
    assert "私密资料" not in ask("group", "小舟呢？")
    p.chat_context.speakers["a"] = "other-account"
    assert "手抄本" not in ask("a", "后来她呢？")
    assert "身边的人" not in ask("a", "我同事小舟今天请假了，怎么办？")
    assert not p.ctx.llm.generate.await_count


def test_first_introduction_requires_actual_mention_in_this_chat(plugin):
    p, at = plugin, plugin.now()
    old = met(p, "old", at-timedelta(days=1), "同学小鹿", "递来一张便签")
    new = met(p, "next", at, "同学小鹿", "她在便签上画了一只猫", root="old")
    def intro(session="a", user="reader"):
        row, = p.living.share_candidates([new], session, at, {"场景": "私聊", "有效亲密度": 2}, user=user)
        return row["_introduction"]
    receipt(p, at, old, "小鹿递来一张便签", sent_at=None, outcome="MaiBot 已受理")
    assert "介绍" in intro()
    receipt(p, at, old, "这张便签真好看")
    assert "介绍" in intro()
    receipt(p, at, old, "小鹿递来一张便签")
    assert "提过" in intro() and "介绍" in intro("b") and "介绍" in intro(user="another")


@pytest.mark.parametrize("index,linked", [(None, True), (1, True), (0, False), (5, False)])
async def test_explanation_in_the_name_and_missing_index(plugin, index, linked):
    p, at = plugin, plugin.now().replace(hour=9)
    old = await visit(p, at, "她把编号看反了，我提议加底线", who="师姐阿岚")
    new = await visit(p, at + timedelta(days=1), "阿岚试了新版标签，能看清编号了",
                      who="师姐阿岚，之前戴护目镜时容易弄反。", related=index)
    assert new["details"]["遇见的人"] == "师姐阿岚"
    assert new.get("circle_id") == (old["id"] if linked else None)


def test_known_person_missing_from_details_requires_visible_scene(plugin):
    p, now = plugin, plugin.now()
    old = met(p, "old", now-timedelta(days=2), "读者小榆", "他请我留一本诗集")
    plan = {"title": "给读者小榆留书", "location": "图书馆", "kind": "work"}
    def check(actual):
        details = {}
        result = circle.record_encounter(p.store, plan, details, [old], None, actual, "", "馆员", "小榆来取诗集了")
        return result, details
    assert check("给书架编号") == ({}, {})
    assert check("取书的读者是另一人") == ({}, {})
    result, details = check("小榆来取诗集")
    assert result["circle_id"] == old["id"] and details["遇见的人"] == "读者小榆"


@pytest.mark.parametrize("index", [1, None])
async def test_distinctive_short_name_in_park_requires_unique_match(plugin, index):
    p, at = plugin, plugin.now().replace(hour=8)
    full = "遛小狗栗子的陶姨"
    first = await visit(p, at, "她给小狗打了个响指", who=full)
    nxt = await visit(p, at + timedelta(days=1), "陶姨让我试了上回的口令，栗子坐了下来", who="陶姨", related=index)
    assert nxt["circle_id"] == first["id"] and circle.person(nxt) == full
    assert circle.appears(nxt, "我刚刚碰到陶姨啦")
    assert not circle.appears(nxt, "今天又碰到了遛小狗栗子的人")
    await visit(p, at + timedelta(days=2), "她刚搬到附近", who="骑单车的陶姨")
    ambiguous = await visit(p, at + timedelta(days=3), "陶姨又见到我，问我周末去哪", who="陶姨", related=index)
    assert not ambiguous.get("circle_id")


def test_earlier_encounter_corrections_and_new_people(plugin):
    p, now = plugin, plugin.now()
    for i in range(3):
        met(p, f"old{i}", now-timedelta(days=8), f"馆员小青{i}", "找地图")
        met(p, f"new{i}", now-timedelta(days=i+1), f"馆员小青{i}", "拿到地图", root=f"old{i}")
    plan = dict(session_id="", location="图书馆", title="借书")
    met(p, "fresh", now, "读者小桃", "问起新书")
    candidates = circle.people_here(p.store, plan, now, "")
    assert [r["id"] for r in candidates] == ["fresh", "new0", "new1"]
    assert circle.people_here(p.store, {**plan, "title": "向小青2还地图"}, now, "")[0]["id"] == "new2"
    p.engine.revise_experience("old1", {"地点": "公园"}, "", "更正地点", "", now)
    assert {r["id"] for r in circle.circle_cards(p.store, now, [])} == {"old0", "old2"}


@pytest.mark.parametrize("scene,details", [
    (None, {}),
    ("读者小舟没来，先帮他留书", {}),
    (None, {"遇见的人": "读者小舟", "互动": "今天没碰见他，等下次再聊"}),
    ("整理了书架，没见到小舟", {"遇见的人": "小舟", "互动": "无"}),
])
def test_mentions_without_interactions_do_not_become_visits(plugin, scene, details):
    p, now = plugin, plugin.now()
    old = met(p, "reader", now - timedelta(days=2), "读者小舟", "他喜欢诗集")
    plan = {"title": "给读者小舟留一本书", "location": "图书馆", "kind": "work"}
    assert not circle.record_encounter(p.store, plan, details, [old], 1, scene, "", "馆员", "今天给小舟留了本诗集")
    assert not details


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
async def test_circle_both_sharing_paths_keep_person_and_one_delivery(plugin, monkeypatch, mode):
    p = plugin
    now = prepare(p, monkeypatch)
    set_time(p, now)
    p.config.proactive.mode = mode
    for e in p.store.all("experience"):
        p.store.put("experience", {**e, "summary": "借到一册绝版书", "details": {
            "地点": "书店", "遇见的人": "背帆布袋的读者", "互动": "她借给我一本绝版诗集"}})
    await p.living.share(now)
    target = p.ctx.maisaka.proactive.trigger if mode == "自然交流" else p.ctx.maisaka.reply.generate
    assert target.await_count == 1
    assert "书店" in target.await_args.args[1] and "介绍" in target.await_args.args[1]
    row, = p.store.session_receipts("chat-a")
    assert row["circle_id"] == row["experience_id"]
    if mode == "自然交流":
        p.living.receipts.turn["chat-a"] = row["id"]
        p.living.receipts.observe("chat-a", [{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "call_id": "x"}}])
        p.chat_context.proactive_turns.add("chat-a")
        assert "背帆布袋的读者" in p.chat_context.build("chat-a", stage="回复")


def test_circle_active_window_prunes_old_links_without_private_map_entries(plugin):
    p, now = plugin, plugin.now()
    p.config.retention.experience_days = 2
    for i in range(26):
        old = met(p, f"old{i}", now-timedelta(days=100), f"读者阿青{i}", "买书")
        met(p, f"new{i}", now-timedelta(days=40-i), f"读者阿青{i}", "还书", root=old["id"])
    met(p, "private", now, "私聊的同事", "只对一个人说", session="a", root="old1")
    p.retention.clean(now)
    assert not p.store.find("experience", "old1")
    assert p.store.find("experience", "old2") and p.store.find("experience", "new2")
    cards = p.life_map([])["circle"]
    assert len(cards) == 24 and "只对一个人说" not in str(cards)
    p.retention.clean(now + timedelta(days=100))
    assert not p.store.find("experience", "old2") and not p.store.find("experience", "new2")
