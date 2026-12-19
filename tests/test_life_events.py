"""生活插曲只影响有实际内容的角色活动，按日程结算一次。"""
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from maiweave.core.models import ActivityOutcome, PlanInput, ShiftScene
from maiweave.life import scenes
from test_activity_connections import set_time
from test_life_scenes import outcome
from test_plugin import plugin
from test_proactive_modes import prepare


def test_event_distribution_and_recovery(monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert scenes.event_roll("一段行程") == scenes.event_roll("一段行程")
    monkeypatch.setattr(scenes, "event_roll", int)
    state = dict(stress=5, mood=8, sleep_debt=0)

    def counts(*effects, **conditions):
        return Counter(scenes.event_tone(i, state, effects, now, **conditions) for i in range(100))

    def incident(hours, duration=4, **fields):
        return dict(id="此前", plan_id="前一项", status="active", mood=-1, half_life_hours=duration / 2,
                    started_at=(now - timedelta(hours=hours)).isoformat(),
                    expires_at=(now + timedelta(hours=duration-hours)).isoformat(), **fields)

    assert counts() == {"平常": 65, "惊喜": 18, "小波折": 12, "不顺": 4, "难过": 1}
    assert counts(long_shift=True)["小波折"] == 14
    assert counts(incident(5)) == {"平常": 82, "惊喜": 18}
    assert counts(incident(6)) == counts()
    assert counts(incident(6), incident(23)) == {"平常": 82, "惊喜": 18}
    assert counts(incident(6), incident(24)) == counts()
    assert counts(incident(47, 48)) == {"平常": 70, "惊喜": 18, "小波折": 12}
    assert counts(incident(48, 48)) == counts()
    assert counts(incident(7, 24, comforted_at=now.isoformat()))["小波折"] == 8
    tension = {**incident(1, 72), "id": "relationship:私聊", "plan_id": "", "reason": "私聊内容"}
    assert counts(tension)["小波折"] == 14
    state.update(sleep_debt=4, stress=48)
    assert counts(tension, long_shift=True, outdoors_bad=True) == {
        "平常": 59, "惊喜": 18, "小波折": 18, "不顺": 4, "难过": 1}
    state["stress"] = 70
    assert counts()["平常"] == 82
    state.update(mood=-15, stress=0)
    assert counts()["平常"] == 82


def activity(p, kind="leisure", minutes=45, title="给书签压花", location="住处"):
    start = p.now().replace(hour=10, minute=0, second=0, microsecond=0)
    end = start + timedelta(minutes=minutes)
    set_time(p, start)
    plan = p.engine.create_plan(PlanInput(kind=kind, title=title, location=location,
                                start=start.isoformat(), end=end.isoformat()), "", start, autonomous=True)
    return plan, start, end


async def test_weather_and_scene_boundaries(plugin, monkeypatch):
    p = plugin
    plan, start, end = activity(p, "study", title="在公园辨认树种", location="公园")
    plan["elapsed_seconds"] = 2700
    monkeypatch.setattr(scenes, "event_roll", lambda key: 82)
    with p.store.db:
        p.store.put("state", {**p.engine.state(), "mood": 10, "stress": 10, "sleep_debt": 0})
    sample = dict(id="weather", source=p.config.world.weather_provider, query=p.world.weather_identity(),
                  label="小雨", outdoor_suitable=False, retrieved_at=start.isoformat())
    with p.store.db:
        p.store.put("world", sample)
    def pick(**changes):
        return p.continuity.scene_event({**plan, **changes}, end)
    assert pick() == ("平常", "")
    p.config.world.weather_enabled = True
    assert pick() == ("小波折", "室外天气为小雨。")
    assert pick(location="住处") == ("平常", "")
    with p.store.db:
        p.store.put("world", {**sample, "retrieved_at": (end - timedelta(days=2)).isoformat()})
    assert pick() == ("平常", "")
    monkeypatch.setattr(scenes, "event_roll", lambda key: 99)
    assert pick()[0] == "难过"
    assert pick(participants=["同伴"])[0] == pick(simulation=False)[0] == pick(autonomous=False)[0] == ""
    assert pick(changes=[{"action": "record_completion"}]) == ("", "")
    assert pick(kind="leisure", decision={"source": "睡前收尾"})[0] == "平常"
    assert pick(kind="leisure", elapsed_seconds=29*60)[0] == "平常"
    assert pick(kind="meal", location="厨房")[0] == pick(kind="rest")[0] == "平常"
    assert pick(book_id="书")[0] == pick(research_query="树种")[0] == "平常"
    assert p.continuity.scene_event(plan, end + timedelta(hours=2))[0] == "平常"


@pytest.mark.parametrize("roll,mood,stress,hours", [(0, 2, -1, 4), (83, -1, 1, 4), (95, -3, 2, 24), (99, -5, 4, 48)])
async def test_event_outcome_and_comfort(plugin, monkeypatch, roll, mood, stress, hours):
    p = plugin
    plan, start, end = activity(p)
    monkeypatch.setattr(scenes, "event_roll", lambda key: roll)
    reason = "压了几天的花瓣粘在纸上了" if mood < 0 else "花瓣透出细细的脉络"
    model = AsyncMock(return_value=ActivityOutcome(**outcome(mood=mood, stress=stress, details={"小插曲": reason})))
    monkeypatch.setattr(p.continuity, "ask", model)
    p.engine.advance(end)
    before = p.engine.state()
    for _ in range(2):
        report = await p.continuity.reflect(plan["id"], end)
    assert model.await_count == 1
    assert p.engine.state()["mood"] == pytest.approx(before["mood"] + mood)
    impact, = p.store.all("effect")
    assert (impact["mood"], impact["stress"], impact["plan_id"]) == (mood, stress, plan["id"])
    assert p.engine.time(impact["expires_at"]) == end + timedelta(hours=hours)
    assert p.mood_reasons(end) == [{"reason": reason, "active": True, "positive": mood > 0}]
    if mood == -5:
        receipts = p.living.receipts
        with p.store.db:
            p.store.put("share_receipt", {"id": "花瓣", "session": "a", "sent_at": end.isoformat(),
                        "topic": reason, "experience_id": report["experience_id"], "expectation": "想被安慰"})
        for i in (1, 2):
            at = end + timedelta(minutes=i)
            msg = receipts.receive("a", "朋友", "抱抱", at)
            receipts.respond("花瓣", "a", "朋友", "抱抱", "answered", at, "安慰", msg)
        impact, = p.store.all("effect")
        assert (impact["mood"], impact["stress"]) == (-2.5, 2)
        assert p.engine.state()["mood"] == pytest.approx(before["mood"] - 2)


@pytest.mark.parametrize("roll,kind,detail,mood", [(99, "rest", "小插曲", -5), (50, "leisure", "小插曲", 2),
                                                  (99, "leisure", "小插曲", 2), (95, "leisure", "过程", -3)])
async def test_plain_or_unsubstantiated_result_has_no_extra_mood(plugin, monkeypatch, roll, kind, detail, mood):
    p = plugin
    plan, start, end = activity(p, kind)
    monkeypatch.setattr(scenes, "event_roll", lambda key: roll)
    model = AsyncMock(return_value=ActivityOutcome(**outcome(mood=mood, stress=2, details={detail: "活动已结束"})))
    monkeypatch.setattr(p.continuity, "ask", model)
    p.engine.advance(end)
    before = p.engine.state()
    await p.continuity.reflect(plan["id"], end)
    assert p.engine.state() == before
    assert not p.store.all("effect") and not p.store.all("emotion")


@pytest.mark.parametrize("kind", ["work", "study"])
async def test_shift_recovery_and_reflection_only_once(plugin, monkeypatch, kind):
    p = plugin
    plan, start, end = activity(p, kind, 90, "海报排版")
    with p.store.db:
        p.store.put("plan", {**plan, "autonomous": False, "routine_id": "固定课表或班次"})
    monkeypatch.setattr(scenes, "event_roll", lambda key: 99)
    scene = ShiftScene(task="调整海报", situation="受委屈", detail="校对稿被误当成旧稿批评了", minutes=10,
                       resolution="找回了原稿")
    ask = AsyncMock(side_effect=[scene, ActivityOutcome(**outcome(mood=-5, stress=5))])
    monkeypatch.setattr(p.continuity, "ask", ask)
    at = start + timedelta(minutes=1)
    p.engine.advance(at)
    active = p.store.get("plan", plan["id"])
    before = p.engine.state()
    await p.continuity.start_shift(active, at)
    await p.continuity.start_shift(active, at)
    assert p.engine.state()["mood"] == before["mood"] - 5
    assert "难过" in ask.await_args.args[0]
    finished = p.engine.advance(end)
    assert p.store.get("plan", plan["id"])["shift_scene"]["done"]
    await p.continuity.reflect(plan["id"], end)
    assert p.engine.state() == finished
    assert ask.await_count == 2 and len(p.store.all("effect")) == len(p.store.all("emotion")) == 1
    assert "小插曲」写具体" not in ask.await_args.args[0]


async def test_shift_help_waits_for_completion_and_has_one_reason(plugin, monkeypatch):
    p = plugin
    plan, start, end = activity(p, "work", 60, "整理货架")
    monkeypatch.setattr(scenes, "event_roll", lambda key: 0)
    result = ShiftScene(task="整理货架", situation="日常", detail="还有两排没放好", minutes=20,
                        payoff="有人搭手", resolution="同事接过了最后一排货，提前忙完了")
    ask = AsyncMock(return_value=result)
    monkeypatch.setattr(p.continuity, "ask", ask)
    at = start + timedelta(minutes=1)
    p.engine.advance(at)
    await p.continuity.start_shift(p.store.get("plan", plan["id"]), at)
    assert p.mood_reasons(at) == []
    p.engine.advance(end)
    p.engine.advance(end + timedelta(minutes=1))
    assert p.mood_reasons(end) == [{"positive": True, "reason": result.resolution, "active": False}]
    assert not p.store.all("effect")


async def test_event_retry_preserves_direction_without_extra_call(plugin, monkeypatch):
    p = plugin
    plan, start, end = activity(p)
    monkeypatch.setattr(scenes, "event_roll", lambda key: 95)
    result = ActivityOutcome(**outcome(mood=-3, stress=2, details={"小插曲": "压花时弄皱了叶片"}))
    ask = AsyncMock(side_effect=[RuntimeError("模型暂时不可用"), result])
    monkeypatch.setattr(p.continuity, "ask", ask)
    p.engine.advance(end)
    with pytest.raises(RuntimeError):
        await p.continuity.reflect(plan["id"], end)
    assert not p.store.all("effect")
    await p.continuity.reflect(plan["id"], end + timedelta(minutes=5))
    assert ask.await_count == 2
    assert all("没达到预期" in call.args[0] for call in ask.await_args_list)
    assert len(p.store.all("effect")) == 1


@pytest.mark.parametrize("mode", ["自然交流", "主动表达"])
@pytest.mark.parametrize("explicit", ["", "随手分享", "想听回应"])
async def test_actual_distress_guides_only_the_selected_private_share(plugin, monkeypatch, mode, explicit):
    p = plugin
    now = prepare(p, monkeypatch)
    p.config.proactive.mode = mode
    p.ctx.chat.get_all_streams.return_value = [{"stream_id": "chat-a", "platform": "qq", "user_id": "alice"}]
    with p.store.db:
        p.store.put("profile", {"id": "档案", "session_id": "chat-a", "user_id": "alice",
                                "intimacy_mode": "manual", "intimacy": 2})
        for event in p.store.all("experience"):
            p.store.delete("experience", event["id"])
    plan, _, end = activity(p)
    p.engine.advance(end)
    monkeypatch.setattr(scenes, "event_roll", lambda key: 99)
    result = ActivityOutcome(**outcome(mood=-5, stress=4, details={"小插曲": "叶片粘在纸上了"},
                                       share_point="明明只差最后一页，叶片却粘住了"))
    monkeypatch.setattr(p.continuity, "ask", AsyncMock(return_value=result))
    record = await p.continuity.reflect(plan["id"], end)
    item = p.store.get("experience", record["experience_id"])
    for kind, level in [("私聊", 1), ("群聊", 3)]:
        found = p.living.share_candidates([dict(item, importance=7)], "chat-a", now,
                                          {"场景": kind, "有效亲密度": level})
        assert found and "_upset" not in found[0]
    p.ctx.llm.generate.side_effect = None
    response = {"send": True, "reason": "想说说这张画", "playful": True}
    if explicit:
        response["expectation"] = explicit
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps(response)}
    await p.living.share(now)
    assert p.ctx.llm.generate.await_count == 1
    assert "这件事仍让你难过" in p.ctx.llm.generate.await_args.args[0]
    row, = p.store.all("share_receipt")
    assert row["expectation"] == (explicit or "想被安慰") and not row.get("playful")
    assert "_upset" not in p.store.get("experience", item["id"])
    with p.store.db:
        p.engine.ease_plan_effects(plan["id"], now)
    found = p.living.share_candidates([item], "private", now, {"场景": "私聊", "有效亲密度": 3})
    assert found and "_upset" not in found[0]
