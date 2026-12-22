"""模拟场景里的见闻与真实聊天分开保存。"""

import re
from datetime import datetime, timedelta
from random import Random
from typing import NamedTuple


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


# 只拆明确指向目的地的赶路动作。“沿河散步”“骑车看风景”本身是活动。
_DEPARTURE = re.compile(
    r"(?:^|[，,。；;])\s*(?:干脆|于是|先)?((?:(?:从|穿|披|裹|戴|撑|沿|冒|搭|乘|坐|骑|一路|顺路|慢慢|步行|小跑)[^，,。；;]{0,24}?)?"
    r"(?:前往|返回|赶往|动身去|出发去|走到|走去|走回|回到?|去|到))"
)
HOME_NAMES = ("住处", "宿舍", "家里", "家")


def split_trip(text, destinations):
    """兼容把赶路和活动写在一起的旧规划。没找到明确分界时保留原文。"""
    for match in _DEPARTURE.finditer(text):
        end = match.end()
        name = next((n for n in destinations if n and text.startswith(n, end)), "")
        if not name:
            continue
        end += len(name)
        suffix = text[end:]
        if suffix.startswith(("的", "旁", "路上", "途中", "附近", "门口")):
            continue
        rest = suffix.lstrip("，,。；;！! ")
        if rest.startswith(("然后", "之后")):
            rest = rest[2:].lstrip("，, ")
        # 单独的沿途见闻仍属于出行，抵达后的散步等活动保留。
        if rest.startswith(("路上", "一路上", "途中", "沿途")) and "，" not in rest:
            return text[match.start(1):], ""
        if re.fullmatch(r"(?:外头|外面|路边)[^，。；]*(?:透透气|吹吹风|散散步)[。！]?", rest):
            return text[match.start(1):], ""
        return text[match.start(1):end], rest
    return "", text


def trip_only(text, destinations):
    """接续里只过滤整条都在赶路的念头，保留「沿河散步，走回宿舍」等有内容的打算。"""
    return bool(_DEPARTURE.match(text)) and not split_trip(text, destinations)[1]


def meal_here(text):
    """把明确另起一句的饭后返程留给下一段实际出行。"""
    return re.split(r"[，,。；;]\s*(?:吃完(?:饭|后)?|饭后)(?:再|就)?(?:走|坐车|步行)?回(?:到)?(?:家|住处|宿舍)", text, 1)[0] or text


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


def event_roll(plan_id):
    """日程编号自带随机性。重试、重启和跨日都沿用同一次取值。"""
    return Random(plan_id).randrange(100)


def event_tone(plan_id, state, effects, now, *, outdoors_bad=False, long_shift=False):
    """每次有内容的活动，平常、惊喜、小波折、不顺、难过的基础占比为 65/18/12/4/1。"""
    roll = event_roll(plan_id)
    if roll < 18:
        return "惊喜"
    if roll < 77 or state["mood"] <= -15 or state["stress"] >= 70:
        return "平常"

    # 只看状态和时间。私聊里发生了什么、牵涉谁，都不带进生活情景。
    setbacks = 0
    recovering = tension = supported = False
    for row in effects:
        age = now - datetime.fromisoformat(row["started_at"])
        if age < timedelta():
            continue
        if row.get("plan_id") and row["mood"] < 0:
            if age < timedelta(hours=6):
                return "平常"
            setbacks += age < timedelta(days=1)
            if age < timedelta(days=2) and row["half_life_hours"] >= 12:
                recovering = True
        if row["status"] == "active" and now < datetime.fromisoformat(row["expires_at"]):
            tension |= row["id"].startswith("relationship:")
            supported |= bool(row.get("comforted_at"))
    if setbacks >= 2 or recovering and roll >= 95:
        return "平常"
    if roll >= 95:
        return "难过" if roll == 99 else "不顺"
    # 赶长班、没睡好等只影响小波折，不放大严重事件的概率。
    strain = sum((long_shift, outdoors_bad, state["sleep_debt"] >= 2, state["stress"] >= 40, tension))
    threshold = 83 - min(6, 2 * strain) + (4 if supported else 0)
    return "小波折" if roll >= threshold else "平常"


class SceneEvent(NamedTuple):
    feeling: str
    work: str
    mood: int
    stress: int
    hours: int


EVENTS = {
    "惊喜": SceneEvent("有件事比预想顺利，带来了小小的惊喜", "日常，payoff填有成就感或有人搭手", 2, -1, 4),
    "小波折": SceneEvent("有个小麻烦，虽然能解决，还是有点扫兴", "返工或赶工", -1, 1, 4),
    "不顺": SceneEvent("认真做的一件事没达到预期，结束时仍有些失落", "返工、赶工或受委屈", -3, 2, 24),
    "难过": SceneEvent("很在意的心血落了空，收尾时还是挺难过的", "受委屈或返工", -5, 4, 48),
}


def event_hint(tone, shift=False):
    if tone == "平常":
        return ("这次是寻常的一段，写实际观察和进展就好。"
                + ("situation填日常，payoff填平常。" if shift else "mood和stress都填0。"))
    event = EVENTS[tone]
    form = (f"按岗位或课程写，situation选{event.work}，在detail交代起因，resolution写实际收尾。"
            if shift else f"details中加「小插曲」用一句话写出具体原因与感受。mood填{event.mood}，stress填{event.stress}。")
    return (f"这次已经发生的插曲是{event.feeling}。{form}"
            "写清让你有这种感受的一个细节，可以是亲手做的选择、看到的东西或当面听到的一句话。"
            "把起因留在这次经历里，想说什么由你决定。独处时只写自己的体验。"
            "保留原有进度、收支和约定，别编事故、损失、关系变故或聊天对象的言行。")


def topic_terms(*parts):
    """用具体事物的连续片段比对主题，活动分类可以不同。"""
    return {part for text in parts if text for part in re.findall(r"(?=([一-鿿]{4}))", text[:600])}


def story_age(now, occurred):
    minutes = max(0, int((now - occurred).total_seconds() / 60))
    age = f"{minutes}分钟前" if minutes < 60 else f"约{minutes // 60}小时前，按回忆说，别说刚刚"
    days = (now.date() - occurred.date()).days
    if days == 1 and minutes < 60:
        return age + "，刚过零点，按相隔的分钟数说"
    day = {0: "今天", 1: "昨天"}.get(days, f"{occurred:%m月%d日}")
    period = next(name for limit, name in ((5, "凌晨"), (11, "上午"), (14, "中午"), (18, "下午"), (24, "晚上"))
                  if occurred.hour < limit)
    return f"{day}{period}，{age}"


def sharing_voice(expectation, playful):
    """选题、发言共用同一份心意，不把选题理由当聊天台词。"""
    if expectation == "想被安慰":
        return "说说哪里让自己难受，可以示弱，给对方留空间。"
    if expectation == "想听回应":
        return "说清自己还在犹豫或好奇的地方，真想听对方意见才问一句。"
    if playful:
        return "有现成的笑点可以随口打趣，别编新经历。"
    return "直说在意的细节或感受，省去反转、俏皮收尾和例行提问。"


def story_context(engine, event, now, recent):
    """讲班内插曲用实际办完的时间。再找同一件事已经发生的后续，旧念头只作当时的想法。"""
    plan = engine.store.find("plan", event.get("plan_id", "")) or {}
    occurred = engine.time(event["occurred_at"])
    scene = plan.get("shift_scene") or {}
    if scene.get("done") and scene.get("finished_at"):
        occurred = min(occurred, engine.time(scene["finished_at"]))
    when = f"{occurred.isoformat(timespec='minutes')}（{story_age(now, occurred)}）"
    if scene.get("later"):
        when = f"先前的事办完于{when}，班中后续发生在{scene['later_at'][:16]}：{scene['later']}"
    if event["source"] != "simulated" or not plan:
        return when, ""
    subject = plan.get("subject")
    anchors = topic_terms(subject) or (topic_terms(event["summary"]) & topic_terms(event.get("share_point")))
    updates = []
    for row in sorted(recent, key=lambda r: engine.time(r["occurred_at"]), reverse=True):
        if (row["source"] != "simulated" or row["session_id"] != event["session_id"] or not row.get("plan_id")
                or row.get("details", {}).get("共同经历") or not usable_experience(row)
                or not engine.time(event["occurred_at"]) < engine.time(row["occurred_at"]) <= now):
            continue
        later = engine.store.find("plan", row["plan_id"]) or {}
        if later.get("status") != "completed" or later.get("participants") or later.get("kind") in {"travel", "sleep", "diary"}:
            continue
        if row.get("details", {}).get("遇见的人") and event.get("details", {}).get("遇见的人") and (
                row.get("circle_id", row["id"]) != event.get("circle_id", event["id"])):
            continue
        if (row.get("previous_encounter_id") == event["id"]
                or later.get("continuation_experience_id") == event["id"]
                or (later.get("shift_scene") or {}).get("previous_experience_id") == event["id"]
                or anchors & topic_terms(later.get("subject"), row["summary"])):
            updates.append(f"{engine.time(row['occurred_at']):%m-%d %H:%M} {row['summary'][:70].rstrip('。')}")
            if len(updates) == 2:
                break
    update = "后来已有进展：" + "；".join(reversed(updates)) + "。已办完的事用过去时。" if updates else ""
    return when, update


def story_words(*parts):
    """用几个分散的细节认回同一话题，忽略常见指代和连接词。"""
    return {word for part in parts if part for word in re.findall(r"(?=([一-鿿]{2}))", part[:400])
            if not re.search(r"[你她我的了在着个这是一那给有不]", word)}


def same_stories(event, subject, history):
    """先找作品名或具体细节，再沿已说过的共同题名找前情。只看本聊天已送达的内容。"""
    if event.get("details", {}).get("遇见的人"):
        history = [item for item in history if not item[0].get("circle_id")
                   or item[0]["circle_id"] == event.get("circle_id", event["id"])]
    parts = subject, event.get("summary"), event.get("share_point")
    topics = topic_terms(*parts)
    core = story_words(*parts)
    words = core | story_words(event.get("next_action"))
    # 一件事可能同时提到几件旧事。只沿最相近的一条找共同题名，不能把几条无关的分享相加。
    best = max(history, key=lambda h: (len(topics & h[1]), len(core & h[2]), len(words & h[2])), default=None)
    if not best:
        return []
    row, names, details = best
    # 经过里可能只是顺带提到旧作，这次想讲的事也得和前情沾边。
    focus = story_words(subject, event.get("share_point") or event.get("summary"))
    if not focus & details:
        return []
    # 共同口头禅不能把两件作品连起来。短片段还要在作品名或原经历中有依据。
    anchor = row.get("share_subject") or row.get("topic") or ""
    if not topics & names:
        common = core & details
        if anchor and not common & story_words(anchor):
            return []
        if len(common) < 2 or len(words & details) < 3:
            # 短题名还要有另一个独立细节，两次原话也要能对上这段题名。
            short = story_words(subject) & details if subject and len(subject) <= 4 else set()
            if not any(set(key).isdisjoint(word) for key in short for word in common):
                return []
            names = {term for term in names if any(key in term for key in short)}
    return [r for r, terms, _ in history if r is row or any(
        name in topics or name in anchor or name in (r.get("share_subject") or r.get("topic") or "")
        for name in terms & names)]


def lookup_target(action, subject="", query=""):
    """辨认行前查证的对象。去参观、做作品和实际办理预约仍是独立的事。"""
    if not action or re.search(r"去看展|进馆参观|入馆参观|买票|订票|购票|提交预约|办理预约", action):
        return ""
    query, subject = query or "", subject or ""
    if not query and not re.search(r"查|核实|核对|确认|问|咨询|打电话|拨|搜|了解|检索|看[看一]", action):
        return ""
    if not re.search(r"开放|开不开|开门|开馆|闭馆|营业|入馆|入园|入场|预约|门票|余票|余位|票价|时刻表", action + subject + query):
        return ""
    for text in (query, subject, action):
        text = re.sub(r"市(?=博物馆|图书馆|美术馆|科技馆|展览馆|体育馆|文化馆)", "", text)
        for part in re.split(r"查|确认|核对|核实|问|了解|看看|搜索|一下|[，。、“”「」《》\s]", text):
            name = re.match(r"([\w·]{2,18}?(?:馆|公园|中心|剧院|景区|展厅|广场|店|车站|书城|校区))", part)
            if name:
                return name[1]
    return ""


def recent_checks(completed, now, parse_time):
    """一次查证当天先放下。三天内已查过两次，等有其他进展再考虑。"""
    seen, postponed = set(), set()
    for plan in completed:
        if (not plan.get("autonomous") or plan.get("session_id") or plan.get("goal_id") or plan.get("routine_id")
                or plan["kind"] not in {"leisure", "study"} or not plan.get("elapsed_seconds")):
            continue
        at = parse_time(plan["end"])
        if not timedelta() <= now - at < timedelta(days=3):
            continue
        key = lookup_target(plan["title"], plan.get("subject"), plan.get("research_query"))
        if key:
            if key in seen or at.date() == now.date():
                postponed.add(key)
            seen.add(key)
    return postponed


def planning_preferences(preferences, completed, now, parse_time, continuations=()):
    """同名偏好按原样本合并。近期重复只影响这次选择，不动长期记录。"""
    totals = {}
    for row in preferences:
        name = row["activity"].strip()
        samples = row.get("samples") or 1
        score, count = totals.get(name, (0, 0))
        totals[name] = (score + row["score"] * samples, count + samples)

    unfinished = {r["experience_id"] for r in continuations if r.get("experience_id") and not r.get("completed")}
    loads, subjects, last_day = {}, [], {}
    window = timedelta(days=3)
    for plan in completed:  # 已按结束时间倒序
        age = now - parse_time(plan["end"])
        if age >= window:
            break
        if (age < timedelta() or plan["kind"] not in {"leisure", "study", "social", "meal"}
                or not plan.get("autonomous") or not plan.get("simulation") or not plan.get("elapsed_seconds")
                or plan.get("experience_id") in unfinished
                or any(plan.get(k) for k in ("session_id", "routine_id", "participants", "book_id", "goal_id", "continuation_id"))):
            continue
        start = parse_time(plan["start"])
        minutes = abs((start.hour - now.hour) * 60 + start.minute - now.minute)
        near = min(minutes, 1440 - minutes) <= 90
        meal = plan["kind"] == "meal"
        label = "" if meal else plan.get("activity_label", "").strip()
        loads[label] = loads.get(label, 0) + (1 - age / window) * (2 if near else 1)
        subject = local_detail(plan.get("subject") or plan["title"])
        if not subject:
            continue
        # 没提取到题名时，只认标题里确实出现的活动，避免按相同地点归类。
        if (label and age < timedelta(days=1)
                and (plan.get("subject") or story_words(label) & story_words(subject))):
            last_day.setdefault(label, []).append(local_detail(plan.get("title") or subject))
        title = re.sub(r"现做现吃|吃留餐|早餐|午餐|晚餐|在家|坐下来|趁热吃", " ", plan["title"]) if meal else ""
        terms = topic_terms(plan.get("subject"), title)
        words = story_words(plan.get("subject"), title)
        item = next((s for s in subjects if s["meal"] == meal and (
            s["name"] == subject or s["terms"] & terms or len(s["words"] & words) >= 2)), None)
        if item is None:
            item = {"name": subject, "terms": terms, "words": words, "meal": meal, "count": 0, "near": 0}
            subjects.append(item)
        elif label and item["count"] == 1:
            loads[label] += 1 - age / window
        item["count"] += 1
        item["near"] += int(near)

    scores = []
    for name, (total, count) in totals.items():
        score = total / count
        if score > 0:
            score /= 1 + loads.get(name, 0) / 2
        scores.append({"activity": name, "score": round(score, 2)})
    repeats = sorted((s for s in subjects if s["count"] > 1),
                     key=lambda s: (s["near"], s["count"]), reverse=True)
    recent = [f"{s['name'][:20]}（{s['count']}次，相近时段{s['near']}次）" for s in repeats[:3]]
    recent.extend(f"{label[:16]}（近24小时{len(titles)}次，上次已完成：{titles[0][:30]}）"
                  for label, titles in last_day.items() if len(titles) >= 2)
    return sorted(scores, key=lambda r: abs(r["score"]), reverse=True)[:8], "、".join(recent[:6])
