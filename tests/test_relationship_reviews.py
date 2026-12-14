"""关系复核使用虚构人物和宿主公开接口的返回结构。"""
from datetime import timedelta
from unittest.mock import AsyncMock
import json

import pytest

from maiweave.core.models import RelationshipChange
from maiweave.interfaces import relationships
from test_plugin import plugin


def prepare(p):
    p.config.memory.enabled = True
    p.ctx.config.get.return_value = {"nickname": "小桃", "alias_names": ["桃子"]}
    p.ctx.person.get_value = AsyncMock(return_value="u")
    p.memory.person_profile = AsyncMock(return_value={"person_name": "阿青", "profile_text": "阿青爱小桃"})
    p.memory.person_facts = AsyncMock(return_value=[fact()])
    answer(p)
    return p.anniversaries.save_profile("阿青", "a", "u", person_id="pid")


def fact(text="阿青是桃子的男朋友", **kw):
    return {**dict(claim_id="first", status="active", scope_type="person", scope_id="pid",
                   profile_section="stable_facts", authority="direct_user", value_text=text), **kw}


def answer(p, relation="恋人", level=3, confirmed=True):
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps(dict(
        relationship=relation, level=level, confirmed=confirmed, reason="双方确认", conflicts=[]))}


@pytest.mark.parametrize("level", range(4))
async def test_manual_scores_and_no_automatic_checks(plugin, level):
    p = plugin
    old = prepare(p)
    args = dict(name="阿青", session_id="a", profile_id=old["id"], person_id="pid", intimacy_mode="manual", intimacy=level)
    await p.ui_save_profile(**args)
    assert tuple(p.engine.relationship("a", "u")[k] for k in relationships.KEYS) == relationships.SCORES[level]
    p.engine.relate("a", "u", RelationshipChange(reason="如约回来", trust=1), p.now())
    await p.ui_save_profile(**args, notes="改备注")
    assert p.engine.relationship("a", "u")["trust"] == relationships.SCORES[level][1] + 1
    relationships.request_check(p, "a", "u")
    await p.reviews.tick(p.now()+timedelta(days=8))
    p.memory.person_facts.assert_not_awaited()
    p.ctx.llm.generate.assert_not_awaited()
    answer(p, "朋友", 1)
    await p.reviews.submit("profile", dict(args, intimacy_mode="auto"))
    assert p.living.intimacy("a", "u") == 1
    assert p.engine.relationship("a", "u")["trust"] == 51


async def test_recheck_skip_unrelated_keep_claim_and_react_to_breakup(plugin):
    p = plugin
    row = prepare(p)
    now = p.now()
    await p.reviews.tick(now)
    assert p.living.intimacy("a", "u") == 3
    assert "阿青是桃子的男朋友" in p.ctx.llm.generate.call_args.args[0]
    assert p.engine.relationship("a", "u")["closeness"] == 85
    p.memory.person_facts.return_value = [fact("最近在看书", claim_id=str(i)) for i in range(500)]
    p.memory.fact = AsyncMock(return_value={"claim": fact()})
    await p.reviews.tick(now + timedelta(days=6))
    assert p.memory.person_facts.await_count == 1
    await p.reviews.tick(now + timedelta(days=7))
    p.memory.fact.assert_awaited_once_with("first")
    assert p.ctx.llm.generate.await_count == 1
    assert "500" in p.store.get("profile", row["id"])["review_state"]["note"]
    p.memory.person_facts.return_value = [fact("阿青和小桃已经分手了", claim_id="new")]
    answer(p, "前任", 1)
    await p.reviews.tick(now + timedelta(days=14))
    assert p.store.get("profile", row["id"])["relationship"] == "前任"
    assert p.living.intimacy("a", "u") == 1
    assert "前任" in p.engine.relationship("a", "u")["history"][-1]["reason"]


async def test_early_check_and_recovery(plugin):
    p = plugin
    profile = prepare(p)
    now = p.now()
    p.config.memory.relationship_days = 0
    await p.reviews.tick(now)
    p.memory.person_facts.assert_not_awaited()
    await p.relationship({"reason": "明确在一起"}, relationship_changed=True, stream_id="a", user_id="u")
    await p.reviews.tick(now + timedelta(minutes=9))
    p.memory.person_facts.assert_not_awaited()
    p.memory.person_facts.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await p.reviews.tick(now + timedelta(minutes=11))
    assert not p.store.get("profile", profile["id"]).get("relationship")
    p.memory.person_facts.side_effect = None
    await p.reviews.tick(now + timedelta(minutes=12))
    assert p.memory.person_facts.await_count == 1
    await p.reviews.tick(now + timedelta(minutes=72))
    assert p.living.intimacy("a", "u") == 3
    answer(p, "普通关系", 0, False)
    await p.reviews.submit("recheck", {"profile_id": profile["id"]})
    assert p.living.intimacy("a", "u") == 3


async def test_evidence_scope_and_validity(plugin):
    p = plugin
    profile = prepare(p)
    now = p.now()
    p.memory.person_facts.return_value += [
        fact("桃子是别人的男朋友", scope_id="another"), fact("桃子的旧男友", status="retracted"),
        fact("桃子的旧恋人", valid_to=now.timestamp()), fact("桃子的未来伴侣", valid_from=now.timestamp()+10)]
    await p.reviews.submit("profile", {"profile_id": profile["id"], "session_id": "a", "person_id": "pid"})
    prompt = p.ctx.llm.generate.call_args.args[0]
    assert "桃子的男朋友" in prompt
    assert not any(x in prompt for x in ("别人的男朋友", "旧男友", "旧恋人", "未来伴侣"))


async def test_manual_upgrade_preserves_previous_interactions(plugin):
    p = plugin
    old = p.anniversaries.save_profile("阿青", "a", "u")
    with p.store.db:
        p.store.put("profile", dict(old, intimacy_mode="manual", intimacy=3))
    relationships.migrate_scores(p)
    assert p.engine.relationship("a", "u")["closeness"] == 85
    p.engine.relate("a", "u", RelationshipChange(reason="下次见", closeness=-2), p.now())
    relationships.migrate_scores(p)
    assert p.engine.relationship("a", "u")["closeness"] == 83


async def test_manual_wins_during_recheck(plugin):
    p = plugin
    row = prepare(p)

    async def switch_mode(*args, **kwargs):
        await p.ui_save_profile("阿青", "a", profile_id=row["id"], person_id="pid", intimacy_mode="manual", intimacy=1)
        return p.ctx.llm.generate.return_value

    p.ctx.llm.generate.side_effect = switch_mode
    await p.reviews.tick(p.now())
    assert p.living.intimacy("a", "u") == 1
    assert "review_state" not in p.store.get("profile", row["id"])


async def test_same_person_one_check_and_manual_isolated(plugin):
    p = plugin
    row = prepare(p)
    p.anniversaries.save_profile("阿青", "b", "u", person_id="pid")
    manual = await p.ui_save_profile("阿青", "c", person_id="pid", intimacy_mode="manual", intimacy=2)
    now = p.now()
    await p.reviews.tick(now)
    await p.reviews.tick(now + timedelta(minutes=1))
    assert p.ctx.llm.generate.await_count == 1
    assert p.store.get("profile", manual["id"]) == manual
    data = await p.ui_editor_records("profile")
    saved = next(r for r in data["records"] if r["id"] == row["id"])
    assert saved["next_review"] == (now + timedelta(days=7)).isoformat()
    assert saved["recent_changes"][0]["reason"].startswith("普通关系")
    assert saved["relationship_reason"] == "双方确认"


async def test_negative_claim_and_unchanged_on_reload(plugin):
    from maiweave.interfaces.review import Reviews
    p = plugin
    row = prepare(p)
    now = p.now()
    p.memory.person_facts.return_value = [fact(polarity="negative")]
    answer(p, "普通关系", 0, False)
    await p.reviews.tick(now)
    assert "否定以下说法" in p.ctx.llm.generate.call_args.args[0]
    assert not p.store.get("profile", row["id"]).get("intimacy")
    await Reviews(p).tick(now+timedelta(hours=1))
    assert p.memory.person_facts.await_count == 1
    p.memory.person_facts.return_value = [fact()]
    answer(p)
    await p.reviews.tick(now+timedelta(days=7))
    assert p.living.intimacy("a", "u") == 3


async def test_old_manual_profile_with_interactions_is_not_reseeded(plugin):
    p = plugin
    saved = p.anniversaries.save_profile("阿青", "a", "u")
    with p.store.db:
        p.store.put("profile", dict(saved, intimacy_mode="manual", intimacy=2))
    p.engine.relate("a", "u", RelationshipChange(reason="交流", trust=2), p.now())
    relationships.migrate_scores(p)
    await p.ui_save_profile("阿青", "a", "u", profile_id=saved["id"], intimacy_mode="manual", intimacy=2)
    assert p.engine.relationship("a", "u")["trust"] == 52


async def test_moving_or_deleting_profile_releases_initial_scores(plugin):
    p = plugin
    args = dict(name="阿青", user_id="u", intimacy_mode="manual", intimacy=3)
    row = await p.ui_save_profile(session_id="a", **args)
    p.engine.relate("a", "u", RelationshipChange(reason="准时赴约", closeness=2), p.now())
    await p.ui_save_profile(session_id="b", profile_id=row["id"], **args)
    assert p.engine.relationship("a", "u")["closeness"] == 2
    assert p.engine.relationship("b", "u")["closeness"] == 85
    await p.ui_delete_profile(row["id"])
    assert p.living.intimacy("b", "u") == 0


@pytest.mark.parametrize("code", [200, 404, 403])
async def test_missing_previous_fact(plugin, monkeypatch, code):
    from io import BytesIO
    from urllib.error import HTTPError

    p = plugin
    row = prepare(p)
    now = p.now()
    row = await relationships.recheck(p, row, now)
    p.memory.person_facts.return_value = [fact("在看书", claim_id=str(i)) for i in range(500)]
    monkeypatch.setattr(p.memory, "uses_host_session", lambda: False)
    monkeypatch.setattr(p.memory, "cookie", lambda: "test")

    def lookup(request, **kwargs):
        assert request.full_url.endswith("/facts/first")
        if code == 200:
            return BytesIO(json.dumps({"success": False, "claim": None, "error": "事实 claim 不存在"}).encode())
        raise HTTPError(request.full_url, code, "error", {}, None)

    monkeypatch.setattr("maiweave.integrations.memory.urlopen", lookup)
    if code == 403:
        with pytest.raises(HTTPError):
            await relationships.recheck(p, row, now)
        assert p.store.get("profile", row["id"]) == row
        return
    checked = await relationships.recheck(p, row, now)
    assert checked["review_state"]["claims"] == []
    assert checked["relationship"] == "恋人"
    assert p.memory.connection["status"] == "已连接"
    assert p.ctx.llm.generate.await_count == 1


async def test_same_evidence_syncs_new_auto_profile_once(plugin):
    p = plugin
    row = prepare(p)
    now = p.now()
    row = await relationships.recheck(p, row, now)
    other = p.anniversaries.save_profile("阿青", "b", "u", person_id="pid")
    manual = p.anniversaries.save_profile("阿青", "c", "u", person_id="pid")
    manual.update(intimacy_mode="manual", intimacy=1, relationship="朋友")
    with p.store.db:
        p.store.put("profile", manual)
    for days in (7, 14):
        row = await relationships.recheck(p, row, now + timedelta(days=days))
        synced = p.store.get("profile", other["id"])
        assert (synced["relationship"], synced["intimacy"]) == ("恋人", 3)
        assert synced["review_state"] == row["review_state"]
        assert p.engine.relationship("b", "u")["closeness"] == 85
        assert len(p.engine.relationship("b", "u")["history"]) == 1
        assert p.store.get("profile", manual["id"]) == manual
    assert p.ctx.llm.generate.await_count == 1


async def test_uncertain_review_does_not_sync_retained_relationship(plugin):
    p = plugin
    row = prepare(p)
    now = p.now()
    row = await relationships.recheck(p, row, now)
    answer(p, "普通关系", 0, False)
    row = await relationships.recheck(p, row, now, force=True)
    other = p.anniversaries.save_profile("阿青", "b", "u", person_id="pid")
    await relationships.recheck(p, row, now + timedelta(days=7))
    assert "relationship" not in p.store.get("profile", other["id"])
