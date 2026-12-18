"""模拟场景里的见闻与真实聊天分开保存。"""

import re


CHAT_BOUNDARY = (
    "生活里可以想起一个人、拍照留念。给聊天对象发消息或照片、对方是否回应都以真实聊天为准。"
    "活动、感想和后续都不要虚构联络、刷手机等回复或代替对方表态。"
)

# 只用于模拟层。普通拍照、当面交谈、等顾客确认等不属于聊天回执。
_CONTACT = re.compile(
    r"等(?:待|着)?(?:对方|用户|你|他|她|恋人|男朋友|女朋友)?(?:的)?(?:回(?:复|信|话|消息)|消息|回应)"
    r"|(?:看|查|刷|翻|等|惦记).{0,12}?(?:对方|用户|你|他|她).{0,5}?(?:回(?:复|信|话|消息|了(?!家|去|来|房|头))|回应|发来消息)"
    r"|(?:手机|聊天框|私聊|聊天窗).{0,10}?(?:有没有新?消息|等.{0,6}回(?:消息|复|信)|新回复)"
    r"|(?:对方|用户|你|他|她)(?:还没|一直没|没有|没|终于|已经|刚刚?)(?:有)?(?:回(?:复|信|话|消息|了(?!家|去|来|房|头))|回应)"
    r"|(?:发|传|分享)(?:送|了|过去|出去|过)?给了?(?:对方|用户|聊天对象|你|他|她|恋人|男朋友|女朋友)"
    r"|给(?:对方|用户|聊天对象|你|他|她|恋人|男朋友|女朋友)(?:发|传|回)(?:送|了|去|过)?.{0,8}?(?:照|图|消息|信息|私信|微信|短信|语音)"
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
    return "，".join(part.strip() for part in re.split(r"[，,。；;！!？?\n]", text)
                    if part.strip() and not imagined_contact(part))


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
