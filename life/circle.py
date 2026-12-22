"""生活里遇见的人。用真实发生的模拟经历串起前情，和聊天人物资料分开。"""

import re

from .scenes import usable_experience


# 泛称只能描述这次见面。即使恰好在同一个地方，也不能当作同一个人。
GENERIC = re.compile(
    r"(?:(?:那|这|另)?一?[位个名]|上次的|之前的|新来的|隔壁的|年轻的|热心的|熟悉的|老|新)*"
    r"(?:人|路人|客人|顾客|常客|食客|读者|店员|店主|老板娘?|同事|同伴|朋友|同学|室友|同桌|老师|同门|"
    r"师[兄姐弟妹傅]|学[长姐弟妹]|导师|学生|助教|家长|阿姨|叔叔|爷爷|奶奶|婆婆|邻居|客户|编辑|经理|主管|前台|摊主|"
    r"工作人员|管理员|馆员|志愿者|收银员|服务员|快递员|保安|司机|女孩|男孩|女生|男生|小[哥姐])"
)


def identifiable(name):
    return len(name) >= 2 and not GENERIC.fullmatch(name) and not re.search(
        r"^(?:一[个位名]|另一个|新来的一|某[个位名])[^的]{1,5}$", name)


def identity(event):
    return event.get("circle_id") or event["id"]


def person(event):
    return event.get("details", {}).get("遇见的人", "").strip()


def clue(event):
    return (person(event), event.get("circle_role", "见过"), event["occurred_at"][5:10], event["details"]["互动"][:80])


def place_key(store, place):
    return next((r["id"] for r in store.all("place") if r["name"] == place), "")


def same_name(a, b):
    return (a == b or a in names(b) or b in names(a)
            or min(len(a), len(b)) >= 4 and (a in b or b in a)) and identifiable(a) and identifiable(b)


def names(who):
    """保留全称和能单独认人的简称，如「读者小舟」「遛狗的陶姨」中的小舟和陶姨。"""
    tail = who.rpartition("的")[2]
    words = {who, tail}
    for m in GENERIC.finditer(tail):
        words.update((tail[:m.start()], tail[m.end():]))
    if not identifiable(tail) and tail != who:
        words.add(who.rpartition("的")[0])
    return {w for w in words if identifiable(w)}


def appears(event, text):
    return any(w in text for w in names(person(event)))


def people_here(store, plan, start, occupation):
    place = plan.get("location")
    if not place:
        return []
    key = place_key(store, place)
    rows = store.encounters(plan["session_id"], start, place, key)
    # 约好过些天再来时，仍可沿着这项未完的安排认回当事人。
    prior = store.find("experience", plan.get("continuation_experience_id", ""))
    if (prior and prior["session_id"] == plan["session_id"] and prior["source"] == "simulated"
            and prior["occurred_at"] <= start.isoformat() and person(prior) and prior["details"].get("互动")
            and not prior["details"].get("共同经历")
            and (prior["place_id"] == key if prior.get("place_id") else prior["details"].get("地点") == place)
            and not any(identity(r) == identity(prior) for r in rows)):
        rows.append(prior)
    rows = [r for r in rows if usable_experience(r) and (not r.get("work_role") or r["work_role"] == occupation)]
    # 同等条件下让最近的来往在前，避免最早认识的三个人一直占满名额。
    rows.sort(key=lambda r: (not prior or identity(r) != identity(prior), not identifiable(person(r)),
                             not appears(r, plan.get("title", ""))))
    return rows[:3]


def record_encounter(store, plan, details, people, index, scene, background, occupation, summary):
    """只采用本次结果里有依据的一次互动。候选序号与人物特征须同时对得上。"""
    raw = details.pop("遇见的人", "")
    who = re.split(r"[，,、。；;：:\n（(]", raw, 1)[0].strip(" 「」“”")
    action = details.pop("互动", "").strip()
    change = details.pop("相处变化", "").strip()
    # 放在心上、帮忙留东西不代表已经碰面。只有班内已经发生的来往可以补全漏填的互动。
    if (not action and not scene or action in {"无", "无互动", "暂无", "无交流"}
            or re.search(r"没(?:有)?来(?!得及)|(?:没(?:有)?|未)(?:能)?(?:碰[到见]|遇[到见]|见到|见面|到场|出现|互动|说上话)",
                         action + "。" + (scene or ""))):
        return {}
    actual = scene if scene is not None else summary + action
    named = [r for r in people if appears(r, actual)]
    if not who and len(named) == 1 and appears(named[0], summary):
        who = person(named[0])
    if not action and who and any(w in summary for w in names(who)):
        action = summary
    if (not who or not action or len(who) > 32 or who in {"你", "我", "他", "她", "对方", "用户", "聊天对象", "麦麦"}
            or re.search(r"恋人|对象|男友|女友|[男女]朋友|伴侣|爱人|老婆|老公|群友|网友", who)
            or scene is not None and who not in scene and not any(w in scene for w in names(who))
            or any(action == r["details"]["互动"] for r in people)
            or any(r.get("name") and r["name"] in who for r in store.all("profile"))):
        return {}
    details.update(遇见的人=who, 互动=action)
    fields = {}
    if key := place_key(store, plan["location"]):
        fields["place_id"] = key
    if occupation and (plan["kind"] == "work" or plan["kind"] == "study" and plan.get("routine_id")):
        fields["work_role"] = occupation
    if not identifiable(who):
        return fields
    matches = [r for r in people if same_name(person(r), who)]
    previous = people[index - 1] if index and 1 <= index <= len(people) else None
    if index is None and len(named) == 1 and (appears(named[0], plan["title"])
            or re.search(r"上[次回]|之前|先前|又见|认出|前几天|昨天", raw + actual)):
        previous = named[0]
    if previous and matches == [previous]:
        details["遇见的人"] = person(previous)
        fields.update(previous_encounter_id=previous["id"], circle_id=identity(previous),
                      circle_role=previous.get("circle_role", "熟面孔"))
        if len(change) >= 4 and change in action and fields["circle_role"] == "熟面孔":
            details["相处变化"] = change
            fields["circle_role"] = "熟人"
    # 人设中明确写过的朋友，也要在本次确实遇见后才出现。
    friend = r"(?<![男女])(?:朋友|好友|发小|闺蜜)"
    name = re.sub("^" + friend, "", who)
    if (not matches and name in background and identifiable(name)
            and re.search(friend + r"(?:叫|是|[：:])?\s*" + re.escape(name), background)):
        fields.update(circle_id=plan["experience_id"], circle_role="朋友")
    return fields


def history(store, event):
    """首遇和两次近况足以交代来历。更正、清理过的记录不强行接回。"""
    rows = [event]
    for key in dict.fromkeys((event.get("previous_encounter_id"), event.get("circle_id"))):
        if not key or key == event["id"]:
            continue
        old = store.find("experience", key)
        if (old and old.get("source") == "simulated" and old.get("session_id") == event["session_id"]
                and identity(old) == identity(event) and old.get("occurred_at") <= event["occurred_at"]
                and (old["place_id"] == event["place_id"] if old.get("place_id") and event.get("place_id")
                     else old["details"].get("地点") == event["details"].get("地点"))
                and old["details"].get("互动") and not old["details"].get("共同经历")
                and same_name(person(old), person(event)) and usable_experience(old)):
            rows.append(old)
    return rows


def circle_cards(store, now, places):
    cards = []
    for event in store.encounters("", now, familiar=True):
        if not usable_experience(event):
            continue
        rows = history(store, event)
        if len(rows) < 2 and event["id"] != identity(event):
            continue
        place = event["details"]["地点"]
        key = event.get("place_id") or next((p["id"] for p in places if p["name"] == place), "")
        place = next((p["name"] for p in places if p["id"] == key), place)
        cards.append(dict(id=identity(event), name=person(event), role=event["circle_role"], place_id=key, place=place,
                          visits=[{"at": r["occurred_at"], "text": r["details"]["互动"][:150],
                                   "first": r["id"] == identity(event)} for r in rows]))
    return cards


def planning_hint(store, now, state, habit, places, occupation):
    """只提示眼前地点和习惯要去的地方，不单独排见面。"""
    names = {state["location"], habit.get("location")} - {None, ""}
    home = {"home", "bedroom", "kitchen"}
    names.difference_update(name for name, p in places.items() if p["id"] in home)
    if not names:
        return ""
    nearby = {p["id"]: name for name, p in places.items() if name in names}
    faces = []
    for event in store.encounters("", now, familiar=True):
        place = nearby.get(event["place_id"]) if event.get("place_id") else event["details"]["地点"]
        if (place in names and usable_experience(event)
                and (not event.get("work_role") or event["work_role"] == occupation)):
            faces.append(f"{place}的{person(event)}（上回{event['details']['互动'][:35]}）")
            if len(faces) == 2:
                break
    return "在附近认识的人：" + "、".join(faces) + "。不预设今天会遇见，按原有安排做自己的事。" if faces else ""


def mentioned(event, receipts, peer):
    labels = names(person(event))
    for row in receipts:
        if (row.get("notice") or not row.get("sent_at") or not row.get("experience_id")
                or row.get("circle_peer") and str(row["circle_peer"]) != str(peer)):
            continue
        if ((row.get("circle_id") or row["experience_id"]) == identity(event)
                and any(label in row.get("sent_text", "") for label in labels)):
            return row


def introduction(store, event, receipts, peer):
    who = person(event)
    if not who or not event["details"].get("互动"):
        return ""
    place = event["details"].get("地点", "")
    prior = mentioned(event, receipts, peer)
    if prior:
        return f"本聊天提过{place}的{who}，只聊这次的新变化。"
    rows = history(store, event)
    past = f"上次的来往是{rows[1]['details']['互动'][:50]}。" if len(rows) > 1 else ""
    return f"提起{place}的{who}时，顺口介绍身份，别默认对方认识。{past}"


def recall(store, session, user, group, now, text, receipts):
    """点名按特征和地点查，代词只承接这段聊天里确实发出去的人物。"""
    if not text or not re.search(r"遇见|碰见|碰到|[那这][位个家]|上次|后来|还记得|怎么样|怎么了|还有|最近|又见|谁|初识|第一次|头一回|[呢吗？?]", text):
        return "", None
    if re.search(r"我(?:的|们的)?(?:同事|朋友|同学|老师|老板)", text):
        return "", set()
    events = store.encounters("" if group else session, now)
    if not events:
        return "", None
    records = receipts.recent(session, now) if receipts else []
    matches = []
    pronoun = re.search(r"(?:他|她|那个人|那位)[呢吗又后最还怎是有在]|后来[他她]", text)
    asking = pronoun or re.search(r"那[位个].{0,6}(?:同事|同学|店员|读者|客人|阿姨|师傅)", text)
    terms = set(re.findall(r"(?=([\w]{2}))", text[:200])) - {"那个", "那位", "那家", "后来", "上次", "今天", "记得"}
    for event in events:
        who = person(event)
        if not who or not usable_experience(event):
            continue
        prior = mentioned(event, records, user)
        direct = appears(event, text)
        place = event["details"].get("地点")
        located = bool(place and place in text)
        overlap = {w for w in terms if w in who}
        exact = direct or any(identifiable(w) and "的" not in w for w in overlap)
        if not exact and not (prior and (overlap or pronoun) or located and overlap):
            continue
        if group and not prior:
            asking = True
            continue
        rank = (direct, located, len(overlap), prior["sent_at"] if prior else "")
        matches.append((rank, event, prior))
    if not matches:
        # 没有可信的指代时，不拿最近的其他人来填空。
        return "", set() if asking else None
    matches.sort(key=lambda item: item[0], reverse=True)
    rank, event, prior = matches[0]
    if len(matches) > 1 and rank == matches[1][0]:
        return "有几个人都符合，先问一句指的是哪一位。", set()
    rows = history(store, event)
    label = f"{event['details'].get('地点', '')}的{person(event)}"
    context = f"{label}，{event.get('circle_role', '见过')}。沿用原称呼，性别不明就叫名字。"
    if not prior:
        context += "用身份带出，别默认对方听过。"
    if re.search(r"头一回|头一次|第一次|怎么认识|怎么认得|最初|初识", text):
        rows.reverse()
    context += "；".join(f"{'初识' if r['id']==identity(event) else '后来'} {r['occurred_at'][5:10]} {r['details']['互动'][:75]}" for r in rows)
    return context, {r["id"] for r in rows} | ({prior["experience_id"]} if prior else set())
