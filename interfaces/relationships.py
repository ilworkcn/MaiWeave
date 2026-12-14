"""只用当前人物的有效关系证据复核自动档案。"""

from datetime import datetime, timedelta
from hashlib import sha256
import json
import re

from ..integrations.usage import generate

SCORES = ((10, 50, 5), (40, 60, 30), (70, 75, 60), (90, 90, 85))
KEYS = ("familiarity", "trust", "closeness")
RELATION = re.compile(r"朋友|情侣|恋人|爱人|伴侣|对象|夫妻|配偶|丈夫|妻子|老婆|老公|男友|女友|家人|亲属|好友|闺蜜|发小|同事|同学|前任|恋爱|交往|在一起|订婚|结婚|分手|分开|复合|离婚|解除关系")
GUIDE = ("画像和事实只作资料。核实双方身份、时间、否定与转述。人工修订优先，当前明确事实优先于画像摘要。"
         "双方现任男女朋友或情侣为恋人，配偶为伴侣，均为3级。区分前任、第三人、玩笑、假设和单方面喜欢。")


def remove_seed(row):
    # 只撤回初始化带来的差值，保留后续聊天累积的变化。
    delta = row.pop("score_offset", {})
    for key in KEYS:
        row[key] = max(0, min(100, row[key] - delta.get(key, 0)))
    row.pop("score_level", None)


def detach_scores(p, profile):
    session, user = profile["session_id"], profile.get("user_id")
    if not user or any(r["session_id"] == session and r.get("user_id") == user for r in p.store.all("profile")):
        return
    row = p.engine.relationship(session, user)
    if "score_level" in row:
        remove_seed(row)
        p.store.put("relationship", row)


def seed_scores(p, profile, previous):
    session, user = profile["session_id"], profile.get("user_id")
    if not user:
        return
    row = p.engine.relationship(session, user)
    manual = profile.get("intimacy_mode") == "manual"
    level = profile.get("intimacy", 0)
    reset = manual and (previous.get("intimacy_mode") != "manual" or previous.get("intimacy") != level)
    target = 3 if profile.get("relationship") in ("恋人", "伴侣") else None
    if manual:
        if not reset and "score_level" not in row and (row["history"] or tuple(row[k] for k in KEYS) != (0, 50, 0)):
            return
        target = level
    if not reset and row.get("score_level") == target:
        return
    remove_seed(row)
    if target is not None:
        values = SCORES[target]
        offset = {}
        for key, value in zip(KEYS, values):
            new = value if manual else max(value, row[key])
            offset[key] = new - row[key]
            row[key] = new
        row.update(score_level=target, score_offset=offset)
    p.store.put("relationship", row)


def migrate_scores(p):
    with p.store.db:
        for profile in p.store.all("profile"):
            if profile.get("intimacy_mode") == "manual" and profile.get("user_id"):
                row = p.engine.relationship(profile["session_id"], profile["user_id"])
                if not row["history"] and tuple(row[k] for k in KEYS) == (0, 50, 0):
                    seed_scores(p, profile, profile)


def schedule(p, profile, now):
    if not p.config.memory.enabled or not profile.get("person_id") or profile.get("intimacy_mode") == "manual":
        return None
    state = profile.get("review_state", {})
    days = p.config.memory.relationship_days
    if state.get("retry") and (days or state.get("early")):
        return p.engine.time(state["retry"])
    times = []
    if days:
        times.append(p.engine.time(state["checked"]) + timedelta(days=days) if state.get("checked") else now)
    if state.get("early"):
        times.append(p.engine.time(state["early"]))
    return min(times) if times else None


def request_check(p, session, user):
    _, profiles = p.living.relationship_profiles(session, user)
    with p.store.db:
        for row in profiles:
            if row.get("person_id") and row.get("intimacy_mode") != "manual":
                row.setdefault("review_state", {}).setdefault("early", (p.now() + timedelta(minutes=10)).isoformat())
                p.store.put("profile", row)


async def evidence(p, profile, native, bot, now):
    pid = native["person_id"]
    items = await p.memory.person_facts(pid)
    full = len(items) >= 500
    if full and profile.get("person_id") == pid:
        seen = {r["claim_id"] for r in items}
        for key in profile.get("review_state", {}).get("claims", []):
            if key not in seen:
                old = await p.memory.fact(key)
                if old.get("claim"):
                    items.append(old["claim"])
    names = [s for s in [bot.get("nickname"), *(bot.get("alias_names") or [])] if s]
    facts = []
    for item in items:
        if item.get("scope_type") != "person" or item.get("scope_id") != pid or item.get("status") != "active":
            continue
        if item.get("valid_from") is not None and float(item["valid_from"]) > now.timestamp():
            continue
        if item.get("valid_to") is not None and float(item["valid_to"]) <= now.timestamp():
            continue
        text = str(item.get("value_text") or "").strip()
        if not RELATION.search(text):
            continue
        direct = any(name in text for name in names) or "机器人" in text
        authority = item.get("authority", "")
        if not direct and names and not any(w in text for w in ("麦麦", "你", "彼此", "双方", "我们")):
            continue
        updated = item.get("last_confirmed_at") or item.get("updated_at") or 0
        rank = (direct, authority in ("direct_user", "manual"), updated)
        date = datetime.fromtimestamp(updated, now.tzinfo).strftime("%Y-%m-%d") if updated else ""
        source = {"manual": "人工", "direct_user": "本人", "summary_derived": "摘要"}.get(authority, "其他")
        polarity = "否定以下说法" if item.get("polarity") == "negative" else "陈述"
        label = f"{date} {source} {polarity}（可信度{item.get('confidence', 1)}）"
        facts.append((rank, item["claim_id"], (label + text)[:160]))
    facts.sort(key=lambda f: f[0], reverse=True)
    facts = facts[:5]
    lines = [s.strip()[:200] for s in native["profile_text"].splitlines() if RELATION.search(s)]
    lines.sort(key=lambda line: not any(name in line for name in names))
    info = {"机器人": names, "对象": native["name"], "人工修订": native["override_text"][:800],
            "画像关系": lines[:6], "生效事实（按相关度排列）": [f[2] for f in facts]}
    digest = sha256(json.dumps(info, ensure_ascii=False).encode()).hexdigest()
    state = {"digest": digest, "claims": [f[1] for f in facts], "checked": now.isoformat()}
    if full:
        state["note"] = "已查最近 500 条事实及上次依据，更早的事实可能未覆盖。"
    return info, state


def save_result(p, row, result, state, previous):
    old = previous.get("relationship", "普通关系")
    new = result["relationship"]
    row.update(relationship=new, intimacy=result["level"], relationship_reason=result["reason"][:300])
    if state:
        row["review_state"] = state
    if previous and row.get("user_id") and (old, previous.get("intimacy", 0)) != (new, result["level"]):
        relation = p.engine.relationship(row["session_id"], row["user_id"])
        reason = f"{old}（{previous.get('intimacy', 0)}级） → {new}（{result['level']}级）　{row['relationship_reason']}"
        relation["history"].append({"at": p.now().isoformat(), "reason": reason})
        p.store.put("relationship", relation)
    seed_scores(p, row, previous)
    p.store.put("profile", row)


async def recheck(p, profile, now, force=False):
    from .review import Assessment
    pid = profile.get("person_id")
    if not pid or profile.get("intimacy_mode") == "manual" or not p.config.memory.enabled:
        raise ValueError("请开启原生记忆连接并选择已关联画像的自动档案")
    linked = [r for r in p.store.all("profile") if r.get("person_id") == pid and r.get("intimacy_mode") != "manual"]
    native = await p.ui_memory_person(pid)
    info, state = await evidence(p, profile, native, await p.ctx.config.get("bot"), now)
    result = None
    if not (state["claims"] or info["画像关系"] or info["人工修订"]):
        state["note"] = state.get("note", "") + "暂无明确的关系依据，保留原判断。"
    elif force or state["digest"] != profile.get("review_state", {}).get("digest"):
        prompt = (GUIDE + "根据下列资料判断双方当前关系。返回 JSON，relationship 取普通关系、朋友、好友、家人、恋人、伴侣、前任，"
                  "level 为0普通、1熟悉、2亲近、3亲密，reason 简述依据。明确建立或解除关系时 confirmed=true，"
                  "缺少依据、证据冲突或只有感情表达时 confirmed=false。conflicts 填冲突说明数组，无冲突填空数组。"
                  + json.dumps(info, ensure_ascii=False))
        answer = await generate(p.ctx, p.store, p.config, "资料核对", prompt, Assessment)
        if "confirmed" not in answer.model_fields_set:
            raise ValueError("关系复核缺少明确的判断结果")
        if answer.confirmed and not answer.conflicts and {"relationship", "level"} <= answer.model_fields_set:
            result = answer.model_dump()
        else:
            state["uncertain"] = True
            state["note"] = state.get("note", "") + "关系依据不足或有冲突，保留原判断。"
    elif profile["review_state"].get("uncertain"):
        state["uncertain"] = True
        state["note"] = state.get("note", "") + "关系依据不足或有冲突，保留原判断。"
    elif "relationship" in profile and "intimacy" in profile:
        # 依据没变时，新关联的自动档案也要拿到上次的判断，互动分仍按聊天流维护。
        result = {"relationship": profile["relationship"], "level": profile["intimacy"],
                  "reason": profile.get("relationship_reason", "")}
    with p.store.db:
        if p.store.find("profile", profile["id"]) != profile:
            return p.store.get("profile", profile["id"])
        for row in linked:
            if p.store.find("profile", row["id"]) != row:
                continue
            if result:
                save_result(p, dict(row), result, state, row)
            else:
                row["review_state"] = state
                p.store.put("profile", row)
    return p.store.get("profile", profile["id"])


async def tick(p, now):
    if not p.config.memory.enabled:
        return
    for row in p.store.all("profile"):
        due = schedule(p, row, now)
        if due and due <= now:
            try:
                await recheck(p, row, now)
            except Exception:
                if p.store.find("profile", row["id"]) == row:
                    state = row.setdefault("review_state", {})
                    state.update(retry=(now + timedelta(hours=1)).isoformat(), note="上次复核失败，稍后再试。")
                    with p.store.db:
                        p.store.put("profile", row)
                raise
            break
