"""长班只结算一次。聊天、时间线和日记都只看到已经发生的进展。"""
from datetime import timedelta

import pytest

from maiweave.core.engine import LifeEngine, public_plan, work_now
from maiweave.core.models import PlanPatch, PlanPromise
from maiweave.life.diary import writing_material
from maiweave.life.scenes import story_context
from test_life_followups import shift
from test_life_scenes import answer, outcome
from test_plugin import plugin


LATER = "背帆布包的读者发现新书架太高，我和她一起把绘本移到了下层。"


async def start(p, at, hours=8, minutes=20, later=LATER, **patch):
    key = shift(p, at, hours, **patch)
    now = at + timedelta(minutes=1)
    p.engine.advance(now)
    p.ctx.llm.generate.return_value = answer(p, task="核对新书", detail="清点中", situation="日常",
        minutes=minutes, resolution="新书已经按分类摆好", later=later)
    await p.continuity.start_shift(p.store.get("plan", key), now)
    return key


@pytest.mark.parametrize("hour,pause", [(9, False), (21, True)])
async def test_long_shift_reveals_progress_once_at_worked_time(plugin, hour, pause):
    p = plugin
    at = p.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    key = await start(p, at)
    first = at + timedelta(minutes=21)
    delay = timedelta(minutes=35 if pause else 0)
    later = first + (at + timedelta(hours=8) - first) / 2 + delay
    assert "later" in p.ctx.llm.generate.call_args.args[0]
    value = PlanPromise(plan_id=key, when="task_completion", action="promise", evidence="核完就回来")
    p.continuity.plan_promise(value, "a", at + timedelta(minutes=2))
    p.chat_context.kinds["a"] = "private"
    for now in [first - timedelta(seconds=1), first, later - timedelta(seconds=1)]:
        p.now = lambda: now
        p.engine.advance(now)
        actual = p.store.get("plan", key)
        assert LATER not in str(public_plan(actual)) and LATER not in str(p.engine.snapshot("a", now))
        assert LATER not in str(await p.ui_life_timeline(key))
        assert LATER not in str(writing_material({"活动": [actual]}))
        assert LATER not in str(p.diary.material(now.date(), now))
        assert LATER not in p.chat_context.build("a", stage="回复")
        if now == first:
            p.continuity.expire_threads(now)
            thread, = p.store.all("thread")
            assert p.continuity.can_report(thread) and thread["due_at"] == first.isoformat()
            if pause:
                p.engine.transition(key, "pause", "", first)
                p.engine.advance(first + delay)
                p.engine.transition(key, "resume", "", first + delay)
    LifeEngine(p.store, p.engine.timezone, now).advance(later)
    p.now = lambda: later
    job = p.store.get("plan", key)
    scene = job["shift_scene"]
    assert scene["finished_at"] == first.isoformat() and scene["later_at"] == later.isoformat()
    assert LATER in work_now(job, later) and LATER in p.chat_context.build("a", stage="回复")
    assert LATER in str(writing_material({"活动": [job]}))
    assert LATER in str(p.diary.material(later.date(), later))
    if at.date() != later.date():
        assert LATER not in str(p.diary.material(at.date(), later))
    end = at + timedelta(hours=8) + delay
    p.now = lambda: end
    p.engine.advance(end)
    p.engine.advance(end + timedelta(seconds=1))
    p.ctx.llm.generate.return_value = answer(p, **outcome(activity="理书", subject="绘本",
        summary="调整了绘本架", details={"遇见的人": "背帆布包的读者", "互动": LATER}))
    await p.continuity.reflect(key, end)
    assert LATER in p.ctx.llm.generate.call_args.args[0] and p.ctx.llm.generate.await_count == 2
    event, = p.store.all("experience")
    assert event["details"]["互动"] == LATER and LATER in event["details"]["班中后续"]
    assert LATER in story_context(p.engine, event, end, [event])[0]
    assert LATER in p.chat_context.build("a", stage="回复")
    rows = (await p.ui_life_timeline(key))["events"]
    assert [r["at"] for r in rows if r["title"] == "班中后续"] == [later.isoformat()]
    assert len(p.store.all("plan")) == 1
    assert sorted(r["amount"] for r in p.store.all("payment")) == [-15, 240]


@pytest.mark.parametrize("case", ["短班", "提前下班", "外部安排", "整班一件事", "没有后续", "虚构联络", "取消"])
async def test_shift_does_not_invent_a_later_scene(plugin, case):
    p = plugin
    at = p.now().replace(hour=9)
    minutes = 450 if case == "整班一件事" else 10
    later = {"没有后续": None, "虚构联络": "给你发了消息"}.get(case, LATER)
    key = await start(p, at, 2 if case == "短班" else 8, minutes, later,
                      session_id="a" if case == "外部安排" else "")
    if case == "提前下班":
        p.engine.change_plan(key, PlanPatch(end=(at + timedelta(hours=2)).isoformat()), "", at + timedelta(minutes=2))
    if case == "取消":
        p.engine.transition(key, "cancel", "", at + timedelta(minutes=2))
    p.engine.advance(at + timedelta(hours=8))
    job = p.store.get("plan", key)
    assert "later" not in job["shift_scene"]
    assert "pending_later" not in str(public_plan(job))
    assert LATER not in str(await p.ui_life_timeline(key))
    assert all("班中后续" not in e["details"] for e in p.store.all("experience"))
