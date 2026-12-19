"""模拟场景里的见闻与真实聊天分开保存。"""

import re
from datetime import timedelta


CHAT_BOUNDARY = (
    "生活里可以想起一个人、拍照留念。发消息、传照片和收到回应只认真实聊天，给朋友发消息也不排进日程。"
    "活动、感想和后续都不要虚构联络、刷手机等回复或代替对方表态。"
)

# 只用于模拟层。普通拍照、当面交谈、等顾客确认等不属于聊天回执。
_RECIPIENT = r"(?:对方|用户|你|他|她|恋人|男朋友|女朋友|[^，。；\n]{0,10}?(?:聊天对象|朋友|好友|聊[^，。；\n]{0,6}的人))"
_CONTACT = re.compile(
    r"等(?:待|着)?(?:对方|用户|你|他|她|恋人|男朋友|女朋友)?(?:的)?(?:回(?:复|信|话|消息)|消息|回应)"
    r"|(?:看|查|刷|翻|等|惦记).{0,12}?(?:对方|用户|你|他|她).{0,5}?(?:回(?:复|信|话|消息|了(?!家|去|来|房|头))|回应|发来消息)"
    r"|(?:手机|聊天框|私聊|聊天窗).{0,10}?(?:有没有新?消息|等.{0,6}回(?:消息|复|信)|新回复)"
    r"|(?:对方|用户|你|他|她)(?:还没|一直没|没有|没|终于|已经|刚刚?)(?:有)?(?:回(?:复|信|话|消息|了(?!家|去|来|房|头))|回应)"
    rf"|(?<!分)(?:发|传|分享)(?:送|了|过去|出去|过)?给了?{_RECIPIENT}"
    rf"|给(?:{_RECIPIENT}|[^，。；\n]{{0,10}}同学)(?:(?:发|传|回|分享)(?:送|了|去|过)?[^，。；\n]{{0,12}}?(?:照|图|消息|信息|私信|微信|短信|语音|问候|过去|出去)|报(?:了|个)?平安)"
    rf"|(?:私信|微信|消息|照片|图片|语音)(?:了|传|转|分享)?给{_RECIPIENT}"
    r"|(?:收到|读到|看见|回复|点开)(?:了)?(?:你|对方|用户)(?:刚刚?|之前)?(?:发来)?的?(?:消息|私信|微信|短信|回复|语音)"
    r"|(?:我刚|刚刚?|已经|之前)(?:跟|和|对)(?:你|对方|用户)(?:说过|提过|讲过|说了|聊了)"
    r"|发完(?:后|就)?(?:收起|放下|把)?手机"
    r"|发(?:送)?(?:了|过)?(?:一[张条个])?(?:照片|图|消息|私信)给(?:对方|用户|你|他|她)"
    r"|(?:照片|图片|消息|私信).{0,6}?(?:发过去|发出去|已发送|已经发|发给了)"
    r"|(?:已(?:经)?|刚刚?|顺便|顺手|随手|拍照)(?:把.{1,12}?)?发(?:送)?(?:了|过)?(?:一[张条个])?(?:照片|图|消息|私信)"
)


def imagined_contact(text):
    return bool(text and _CONTACT.search(text))


def local_detail(text):
    """保留同一句里独立成立的活动，如画画、吃饭和拍照。"""
    if not imagined_contact(text):
        return text or ""
    kept = []
    after_message = False
    for part in re.split(r"[，,。；;！!？?\n]", text):
        part = part.strip()
        if not part:
            continue
        if imagined_contact(part):
            after_message = True
            continue
        # 随消息附带的话不能单独成为活动。后续独立的动作仍保留。
        if part.startswith("附一句") or after_message and re.match(
                r"(?:顺便|顺带|再)?(?:问问|说说|讲讲|聊聊|等你|等对方|告诉你|发完|问对方)", part):
            continue
        kept.append(part)
        after_message = False
    return "，".join(kept)


def usable_experience(row):
    if row.get("source") != "simulated":
        return True
    return not (imagined_contact(row["summary"]) or imagined_contact(row.get("share_point"))
                or imagined_contact(row.get("score_reason"))
                or any(imagined_contact(value) for value in row.get("details", {}).values() if isinstance(value, str)))


def planning_effects(effects, recent):
    plans = {e["plan_id"] for e in recent if e.get("plan_id")}
    seen = {e["summary"].strip() for e in recent}
    selected = []
    for row in sorted(effects, key=lambda r: r.get("started_at", ""), reverse=True):
        reason = row["reason"].strip()
        if row.get("plan_id") in plans or reason in seen:
            continue
        seen.add(reason)
        selected.append(row)
        if len(selected) == 4:
            break
    return list(reversed(selected))


def topic_terms(*parts):
    """用具体事物的连续片段比对主题，活动分类可以不同。"""
    return {part for text in parts if text for part in re.findall(r"(?=([一-鿿]{4}))", text[:600])}


def planning_preferences(preferences, completed, now, parse_time, continuations=()):
    """同名偏好按原样本合并。近期重复只影响这次选择，不动长期记录。"""
    totals = {}
    for row in preferences:
        name = row["activity"].strip()
        samples = row.get("samples") or 1
        score, count = totals.get(name, (0, 0))
        totals[name] = (score + row["score"] * samples, count + samples)

    unfinished = {r["experience_id"] for r in continuations if r.get("experience_id") and not r.get("completed")}
    loads, subjects = {}, []
    window = timedelta(days=3)
    for plan in completed:  # 已按结束时间倒序
        age = now - parse_time(plan["end"])
        if age >= window:
            break
        if (age < timedelta() or plan["kind"] not in {"leisure", "study", "social"}
                or not plan.get("autonomous") or not plan.get("simulation") or not plan.get("elapsed_seconds")
                or plan.get("experience_id") in unfinished
                or any(plan.get(k) for k in ("session_id", "routine_id", "participants", "book_id", "goal_id", "continuation_id"))):
            continue
        start = parse_time(plan["start"])
        minutes = abs((start.hour - now.hour) * 60 + start.minute - now.minute)
        near = min(minutes, 1440 - minutes) <= 90
        label = plan.get("activity_label", "").strip()
        loads[label] = loads.get(label, 0) + (1 - age / window) * (2 if near else 1)
        subject = local_detail(plan.get("subject") or plan["title"])
        if not subject:
            continue
        # 无题名时只比对完整标题，免得“在住处窗边”等地点或动作被误认成同一作品。
        terms = topic_terms(plan.get("subject"))
        item = next((s for s in subjects if s["name"] == subject or s["terms"] & terms), None)
        if item is None:
            item = {"name": subject, "terms": terms, "count": 0, "near": 0}
            subjects.append(item)
        item["count"] += 1
        item["near"] += int(near)

    scores = []
    for name, (total, count) in totals.items():
        score = total / count
        if score > 0:
            score /= 1 + min(loads.get(name, 0), 4) / 4
        scores.append({"activity": name, "score": round(score, 2)})
    repeats = sorted((s for s in subjects if s["count"] > 1),
                     key=lambda s: (s["near"], s["count"]), reverse=True)
    recent = "、".join(f"{s['name'][:20]}（{s['count']}次，相近时段{s['near']}次）" for s in repeats[:3])
    return sorted(scores, key=lambda r: abs(r["score"]), reverse=True)[:8], recent
