"""首页真实记录汇总、跨日轨迹与阅读关联。"""
from datetime import timedelta
import json
from test_plugin import plugin
from maiweave.core.models import PlanInput

async def test_dashboard_empty_is_readonly(plugin):
    before=plugin.store.db.total_changes
    data=await plugin.ui_dashboard()
    assert data['current'] is None and data['timeline']==[]
    assert data['book'] is None and data['diary'] is None
    assert data['usage']['calls']==0
    assert 'history' not in data
    assert plugin.store.db.total_changes==before
    assert '.' not in data['now']
    json.dumps(data,allow_nan=False)

async def test_dashboard_clips_cross_midnight_and_excludes_cancelled(plugin):
    now=plugin.now(); midnight=now.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)
    plan=plugin.engine.create_plan(PlanInput(title='跨日睡眠',kind='sleep',start=(midnight-timedelta(minutes=30)).isoformat(),end=(midnight+timedelta(hours=7)).isoformat()),'',now-timedelta(days=1))
    today=await plugin.ui_dashboard();tomorrow=await plugin.ui_dashboard(1)
    assert today['timeline'][0]['end_minute']==1440
    assert tomorrow['timeline'][0]['start_minute']==0
    assert tomorrow['timeline'][0]['end_minute']==420
    plan['status']='cancelled'
    with plugin.store.db:plugin.store.put('plan',plan)
    assert (await plugin.ui_dashboard())['timeline']==[]

async def test_dashboard_book_note_is_from_current_book(plugin):
    with plugin.store.db:
        plugin.store.put('book',{'id':'a','title':'甲书','author':'甲','status':'阅读中','read_characters':50,'characters':100})
        plugin.store.put('runtime',{'id':'current_book','book_id':'a'})
        for book,at in [('a','2026-01-01'),('b','2026-02-01')]:
            plugin.store.put('book_note',{'id':book,'book_id':book,'status':'已完成','finished_at':at,'thoughts':book+'感想','question':book+'疑问'})
    result=await plugin.ui_dashboard()
    assert result['book']['thoughts']=='a感想' and result['book']['question']=='a疑问'
    assert result['book']['progress']==50

async def test_dashboard_activity_band_follows_trend_not_selected_day(plugin):
    now = plugin.now()
    plan = plugin.engine.create_plan(PlanInput(title="午后散步", kind="leisure",
        start=(now - timedelta(hours=2)).isoformat(), end=(now - timedelta(hours=1)).isoformat()), "", now - timedelta(days=1))
    plan["status"] = "completed"
    with plugin.store.db:
        plugin.store.put("plan", plan)
    bands = (await plugin.ui_dashboard(1))["activity_bands"]
    assert bands == (await plugin.ui_dashboard(-1))["activity_bands"]
    assert len(bands) == 1 and bands[0]["start"] == plan["start"]
    plan["status"] = "cancelled"
    with plugin.store.db:
        plugin.store.put("plan", plan)
    assert not (await plugin.ui_dashboard())["activity_bands"]


async def test_person_card_matches_both_session_and_user(plugin):
    from maiweave.core.models import RelationshipChange
    now = plugin.now()
    profile = plugin.anniversaries.save_profile("小满", "room", "one")
    plugin.anniversaries.save_date(profile["id"], "相识", "solar", now.month, now.day)
    plugin.engine.relate("room", "one", RelationshipChange(trust=1, reason="如约回来"), now)
    with plugin.store.db:
        for i in range(6):
            plugin.store.put("experience", {"id": str(i), "summary": str(i), "occurred_at": now.isoformat(),
                "session_id": "other" if i == 5 else "room", "details": {"共同经历": "two" if i == 4 else "one"}})
    row = (await plugin.ui_editor_records("profile"))["records"][0]
    assert [m["title"] for m in row["moments"]] == ["3", "2", "1"]
    assert row["recent_changes"][0]["reason"] == "如约回来"
    assert row["next_date_info"]["days_left"] == 0


async def test_dashboard_short_walk_and_food_budget(plugin):
    now = plugin.now().replace(hour=9, minute=0, second=0, microsecond=0)
    plan = plugin.engine.create_plan(PlanInput(title="前往厨房", kind="travel", location="厨房",
        start=now.isoformat(), end=(now+timedelta(minutes=1)).isoformat()), "", now)
    with plugin.store.db:
        plugin.store.put("plan", {**plan, "route": plugin.spatial.route("住处", "厨房")})
    data = await plugin.ui_dashboard()
    assert next(p for p in data["timeline"] if p["id"] == plan["id"])["short_move"]
    assert data["spending_room"] == plugin.engine.wallet.spending_room(now, [])


def test_share_card_separates_notices_and_cooldown(plugin):
    now = plugin.now()
    plugin.config.proactive.session_ids = ["private"]
    with plugin.store.db:
        for i in range(2):
            at = (now - timedelta(minutes=1-i)).isoformat()
            plugin.store.put("share_receipt", {"id": str(i), "session": "private", "created": at,
                "sent_at": at,"sent_text": ["上次的小兔子织好了","约好的提醒"][i],
                "outcome": "实际已发送", "notice": bool(i), "plan_promise": bool(i)})
    row = plugin.living.share_summary(now)[0]
    assert row["share_mood"]["sent_text"] == "上次的小兔子织好了"
    assert row["last_counted"] == (now-timedelta(minutes=1)).isoformat()
    assert row["last_sent"] == now.isoformat()


async def test_week_and_rule_preview_are_read_only(plugin):
    now = plugin.now()
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    start = monday - timedelta(minutes=20)
    with plugin.store.db:
        for status in ("completed", "cancelled"):
            plugin.store.put("plan", {"id": status, "title": "夜读", "kind": "leisure", "status": status,
                                      "start": start.isoformat(), "end": (monday + timedelta(minutes=20)).isoformat()})
    before = plugin.store.db.total_changes
    result = await plugin.ui_editor_read("schedule", "view_data", '{"week_offset":0}')
    assert len(result["days"]) == 7
    assert [p["start"] for p in result["days"][0]["items"]] == ["00:00"]
    assert (await plugin.ui_schedule(week_offset=-1))["days"][-1]["items"][0]["end"] == "24:00"
    draft = dict(anchor_date=(monday + timedelta(days=7)).date().isoformat(), frequency="weekly",
                 interval=1, weekdays=["周二"], start_time="08:00", duration_minutes=45, location="厨房")
    preview = await plugin.ui_schedule(draft=json.dumps(draft))
    assert (monday + timedelta(days=8)).date().isoformat() in preview["summary"]
    assert "07:59" in preview["summary"] and "08:45" in preview["summary"]
    assert plugin.store.db.total_changes == before


async def test_book_time_and_filtered_notes(plugin):
    midnight = plugin.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    with plugin.store.db:
        plugin.store.put("plan", dict(id="read", book_id="book", status="completed", elapsed_seconds=900,
                                     start=(midnight-timedelta(minutes=10)).isoformat(),
                                     end=(midnight+timedelta(minutes=20)).isoformat()))
        for n in range(12):
            plugin.store.put("book_note", dict(id=str(n), book_id="book", status="已完成",
                                               chapter_title="初遇" if not n else "重逢",
                                               finished_at=(midnight+timedelta(minutes=n)).isoformat()))
    shelf = await plugin.ui_books("book", query="初遇")
    assert [d["minutes"] for d in shelf["reading_week"]][-3:] == [10, 5, 0]
    assert shelf["notes_total"] == 1 and shelf["notes"][0]["id"] == "0"


async def test_layout_choices_are_independent(plugin):
    await plugin.ui_save_layout("overview", "compact")
    await plugin.ui_editor_write("schedule", "layout", '{"page":"schedule","choice":"routine"}')
    assert (await plugin.ui_dashboard())["compact_map"]
    assert plugin.store.get("runtime", "webui_layout")["schedule"] == "routine"


async def test_timeline_reschedule_shows_local_ranges(plugin):
    start = plugin.now().replace(hour=14, minute=44, second=19, microsecond=538069)
    end = start + timedelta(minutes=30)
    next_start = (start + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    next_end = next_start + timedelta(minutes=30)
    before = dict(start=start.isoformat(), end=end.isoformat(), location="住处")
    after = dict(start=next_start.isoformat(), end=next_end.isoformat(), location="办公室")
    plan = dict(id="moved", title="核对报销", created_at=start.isoformat(), motivation="整理发票",
                changes=[dict(at=start.isoformat(), before=before, after=after)])
    plugin.store.put("plan", plan)
    event = (await plugin.ui_life_timeline("moved"))["events"][-1]
    assert event["edits"][0]["before"].endswith("14:44–15:14")
    assert event["edits"][0]["after"].endswith("09:00–09:30")
    assert event["edits"][1] == dict(label="地点", before="住处", after="办公室")
    assert "T14:" not in event["text"] and "+08:00" not in event["text"]
    assert plugin.store.get("plan", "moved") == plan
    changed = plugin.timeline_changes(dict(before=dict(start=start.isoformat()), after=dict(start=next_start.isoformat())), start)
    assert changed[0]["label"] == "开始时间" and changed[0]["after"].endswith("09:00")
    night = start.replace(hour=23, minute=45)
    changed = plugin.timeline_changes(dict(before=before, after=dict(start=night.isoformat(), end=(night+timedelta(minutes=30)).isoformat())), start)
    assert "23:45–" in changed[0]["after"] and changed[0]["after"].endswith("日 00:15")


async def test_dashboard_and_sharing_bound_full_reads(plugin, monkeypatch):
    from collections import Counter

    p = plugin
    now = p.now().replace(hour=12)
    p.config.life.schedule_enabled = False
    cfg = p.config.proactive
    cfg.enabled = cfg.group_enabled = True
    cfg.session_ids = ["a", "b", "c"]
    cfg.daily_limit = 1
    with p.store.db:
        for session in cfg.session_ids:
            p.store.put("share_receipt", dict(id=session, session=session, created=now.isoformat(),
                        sent_at=now.isoformat(), settled=True, record_id="old", outcome="实际已发送"))
        for i in range(12):
            p.store.put("experience", dict(id=str(i), session_id="a" if i % 2 else "", summary=str(i),
                        occurred_at=now.isoformat(), importance=3, score_reason="", source="reported", details={}))

    reads = Counter()
    original = p.store.all

    def counted(category, **kwargs):
        reads[category] += 1
        return original(category, **kwargs)

    monkeypatch.setattr(p.store, "all", counted)
    await p.living.share(now)
    assert {r["session"] for r in p.living.share_decisions if "1/1" in r["reason"]} == set(cfg.session_ids)
    assert reads["share_receipt"] <= 1 and reads["experience"] == 0
    reads.clear()
    monkeypatch.setattr(p, "now", lambda: now)
    panel = await p.ui_dashboard()
    assert [row["sent"] for row in panel["share_summary"]] == [1, 1, 1]
    assert reads["plan"] <= 1 and reads["share_receipt"] <= 1 and reads["experience"] == 0
    assert panel["experience_count"] == 12 and len(panel["moments"]) == 4
