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
