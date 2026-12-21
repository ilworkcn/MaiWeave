"""按 MaiBot 人物身份保存近期陈述与后续活动。"""

import re
from collections import deque
from uuid import uuid4
from datetime import timedelta


CHECKIN_TOPICS = (r"睡|醒|失眠|熬夜|困|累", r"上班|下班|加班|开会|忙|赶工|工作|出差|回家",
                  r"考试|上课|复习", r"吃|饭|胃口|饿")


class Presence:
    def __init__(self, living):
        self.living = living
        self.engine = living.engine
        self.store = self.engine.store
        self.offered = {}
        self.private_notes = deque(maxlen=64)

    def remember_private(self, session, user, text, now):
        """只暂存本人说过的一句近况，供同一私聊自然接话。与有到期时间的提醒分开。"""
        peer = (session, str(user))
        notes = self.private_notes
        while notes and now - notes[0][1] >= timedelta(hours=36):
            notes.popleft()
        if self.quiet_request(text) or re.search(r"不想(?:说|聊|提|谈)|别(?:再)?(?:问|提|记)|保密|忘了这", text):
            self.private_notes = deque((r for r in notes if r[0] != peer), maxlen=notes.maxlen)
            return
        if (not user or not self.living.config.context.people or not 4 <= len(text) <= 80
                or re.search(r"[?？]|https?://|\d{6}|(?:你|他|她|朋友|同事|有人|如果|假如|提醒|记得|晚安|明天见|吗|么|怎么)", text)
                or not re.search(r"(?:我|刚|才|最近|今天|昨晚|昨夜|中午|晚上|早上|这两天)", text)
                or not any(re.search(topic, text) for topic in CHECKIN_TOPICS)
                or self.living.intimacy(*peer) < 2):
            return
        notes.append((peer, now, text))

    def private_hint(self, session, user, now, *, after=None, before=None, answer=""):
        """只在已有问候或问近况的机会使用，按原话时间区分昨天和今天。"""
        if not user or not self.living.config.context.people or self.living.intimacy(session, str(user)) < 2:
            return ""
        for peer, at, text in reversed(self.private_notes):
            if (peer == (session, str(user)) and timedelta() <= now - at < timedelta(hours=36)
                    and (not after or at > after) and (not before or at < before)):
                fact = f"对方在{at:%m-%d %H:%M}说过「{text}」。"
                if answer:
                    if (not re.fullmatch(r"(?:今天|现在|感觉)?(?:一般|还好|还行|不太好|好多了)[啦呀吧啊呢。！! ]*", answer.strip())
                            and not any(re.search(t, text) and re.search(t, answer) for t in CHECKIN_TOPICS)):
                        return ""
                    return fact + "这只是你听过的背景。对方正在讲刚才发生的事。顺着那个场面说一句自己的反应，先陪对方聊这件事，省去复述、盘问和作息建议。"
                return fact + "这是当时的情况。只围绕这一件事问一个具体问题，省去泛泛的寒暄。"
        return ""

    @staticmethod
    def quiet_request(text):
        return bool(re.search(
            r"(?:^|[，。！,!\s]|之前|以前|期间|点前|半前|分前|(?<=\d)前)(?:今天|今晚|这会儿|暂时)?(?:请)?(?:先)?"
            r"(?:别|不要)(?:再)?(?:主动)?(?:来找我|找我|联系我|给我发消息|发消息给我|打扰我)(?:了|啦|哦)?(?:$|[，。！,!\s])",
            text.strip()))

    @staticmethod
    def quiet_until(text, now):
        """明确说出的截止时间在接收时生效，模糊时间交给 Planner。"""
        match = re.search(r"(明天|明早|明晚|今晚|今天|早上|上午|下午|晚上)?\s*"
                          r"(\d{1,2}|[一二两三四五六七八九十]{1,3})(?:点(半|\d{1,2}分?)?|[:：](\d{2}))之?前", text)
        if not match:
            if text.startswith("今天"):
                return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return None
        period, hour, minute, digital = match.groups()
        if hour.isdigit():
            hour = int(hour)
        else:
            digits = "零一二三四五六七八九"
            left, ten, right = hour.replace("两", "二").partition("十")
            if len(left) > 1 or len(right) > 1 or "十" in right:
                return None
            hour = (digits.index(left or "一") * 10 + digits.index(right)) if ten else digits.index(left)
        minute = 30 if minute == "半" else int((minute or digital or "0").rstrip("分"))
        if period in {"今晚", "明晚", "下午", "晚上"} and 1 <= hour < 12:
            hour += 12
        if hour > 23 or minute > 59:
            return None
        end = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if (period or "").startswith("明") or (not period and end <= now):
            end += timedelta(days=1)
        return end if end > now else None

    def declare(self, session, user, status, now, until=""):
        person = self.living.person_key(session, user)
        hours = {"准备睡觉": 12, "忙碌": 4, "外出": 6, "空闲": 2, "免打扰": 12}
        if status not in hours:
            raise ValueError("请选择准备睡觉、忙碌、外出、免打扰或空闲")
        if not person:
            raise ValueError("请先关联当前发言人的 MaiBot 人物身份")
        prior = self.store.find("person_state", person)
        if (prior and prior["status"] == "免打扰" and self.engine.time(prior["expires_at"]) > now
                and status not in {"空闲", "免打扰"}):
            return prior
        expires = self.engine.time(until) if until else now + timedelta(hours=hours[status])
        if status == "准备睡觉" and not until:
            sharing = self.living.config.proactive
            hour = self.living.config.life.wake_hour if sharing.start_hour == sharing.end_hour else sharing.start_hour
            morning = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if morning <= now:
                morning += timedelta(days=1)
            # 清晨才睡也留出一段完整休息；白天补觉沿用原来的有效期。
            expires = min(expires, max(morning, now + timedelta(hours=3)))
        if expires <= now:
            raise ValueError("近况结束时间应晚于当前时间")
        record = {"id": person, "status": status, "source": "reported", "session_id": session,
                  "user_id": user, "said_at": now.isoformat(),
                  "expires_at": expires.isoformat(), "explicit_until": bool(until),
                  "activity": {session: {"user_id": user, "at": now.isoformat()}}}
        with self.store.db:
            self.store.put("person_state", record)
        return record

    def receive(self, session, user, text, now):
        if not text.strip() or text.lstrip().startswith("/"):
            return
        person = self.living.person_key(session, user) if user else None
        if not person:
            return
        # 明确的当前陈述即时记录，其余表达由 Planner 结合上下文调用工具。
        statements = {
            "准备睡觉": r"(?:@\S+\s+)?(?:我)?(?:先|准备|要)?(?:去睡了|睡觉了|去睡觉了|洗个澡就睡了|洗完澡就睡了)(?:啊|呀|啦|哦|哈)?(?:[，,。！!\s]+晚安)?",
            "忙碌": r"(?:我)?(?:先|要)?(?:去忙了|忙去了|去工作了|去开会了|去?开个会|去?开会)(?:[，, ]*(?:晚点|一会儿?|等下)回(?:你|消息)?)?",
            "外出": r"(?:我)?(?:先|要)?(?:出门了|出去了|出门一趟)(?:[，, ]*晚点回(?:你|消息)?)?",
            "空闲": r"(?:我)?(?:刚|已经)?(?:忙完了|回来了|起床了|睡醒了|下班了)",
        }
        line = re.sub(r"^(?:好累|累了|有点累|太困了|好困|我困了|那我先走了|好啦|嗯嗯)[，,。 ]+", "", text.strip())
        status = next((status for status, pattern in statements.items()
                       if re.fullmatch(pattern, line.rstrip("。！!～~"))), None)
        if self.quiet_request(line):
            until = self.quiet_until(line, now)
            if until or not re.search(r"点|之前|以前|期间|[:：]", line):
                self.declare(session, user, "免打扰", now, until.isoformat() if until else "")
        elif re.fullmatch(r"(?:现在)?(?:可以主动找我了|可以联系我了|解除免打扰)[。！!]*", line):
            self.declare(session, user, "空闲", now)
        elif status:
            prior = self.store.find("person_state", person)
            if not prior or prior["status"] != "免打扰" or self.engine.time(prior["expires_at"]) <= now:
                self.declare(session, user, status, now)
        record = self.store.find("person_state", person)
        if not record:
            return
        if self.engine.time(record["expires_at"]) <= now:
            with self.store.db:
                self.store.delete("person_state", person)
            return
        record["activity"][session] = {"user_id": user, "at": now.isoformat()}
        record["activity"] = {key: value for key, value in record["activity"].items()
                              if now - self.engine.time(value["at"]) < timedelta(minutes=30)}
        with self.store.db:
            self.store.put("person_state", record)

    def context(self, session, now):
        result = []
        for record in self.store.all("person_state"):
            activity = record["activity"].get(session)
            if (self.engine.time(record["expires_at"]) <= now or not activity
                    or now - self.engine.time(activity["at"]) >= timedelta(minutes=30)):
                continue
            if record["status"] == "准备睡觉" and record.get("elsewhere"):
                continue
            later = self.engine.time(activity["at"]) > self.engine.time(record["said_at"])
            result.append({"user_id": activity["user_id"], "person_id": record["id"],
                           "statement": record["status"], "said_at": record["said_at"], "source": "reported",
                           "expires_at": record["expires_at"],
                           "activity": "此后仍在发言" if later else "刚刚作出陈述",
                           "observed_at": activity["at"], "activity_source": "observed",
                           "same_chat": record["session_id"] == session})
        return result

    def targets(self, session, now):
        """接收资料关联的人物近况，供主动交流选择时机。"""
        people = {p.get("person_id") for p in self.store.all("profile") if p["session_id"] == session}
        people.update(r["person_id"] for r in self.store.all("identity") if r["session_id"] == session)
        return [{"person_id": r["id"], "status": r["status"], "said_at": r["said_at"], "expires_at": r["expires_at"],
                 "explicit_until": r.get("explicit_until", True), "active_here": bool(r["activity"].get(session) and
                    self.engine.time(r["activity"][session]["at"]) > self.engine.time(r["said_at"]) and
                    now - self.engine.time(r["activity"][session]["at"]) < timedelta(minutes=30))}
                for r in self.store.all("person_state") if r["id"] in people and self.engine.time(r["expires_at"]) > now]

    def hold_state(self, session, now, states=None):
        """取当前有效的近况，调用方负责区分私聊和群聊。"""
        if states is None:
            states = self.targets(session, now)
        states = [r for r in states if r["status"] in {"忙碌", "外出", "免打扰"}
                  or (r["status"] == "准备睡觉" and not r["active_here"])]
        return max(states, key=lambda r: (r["status"] == "免打扰", self.engine.time(r["expires_at"])), default=None)

    async def pause(self, session, now, states=None):
        """私聊暂停普通分享，群聊里的其他人照常交流。"""
        hold = self.hold_state(session, now, states)
        return hold if hold and session in await self.living.private_share_sessions() else None

    async def observe_group(self, message, now):
        """把群里遇见同一人的机会留给当前群聊。"""
        receipts = self.living.receipts
        if any(r.get("mode") == "群聊接话" and r["outcome"] == "MaiBot 已受理" for r in self.store.all("share_receipt")):
            await receipts.refresh(now)
        info = message.get("message_info", {})
        text = (message.get("processed_plain_text") or "").strip()
        if not info.get("group_info") or not text or text.startswith("/") or not self.living.config.proactive.enabled or not self.living.config.proactive.group_enabled:
            return
        user = str(info.get("user_info", {}).get("user_id", ""))
        person = self.living.person_key(message["session_id"], user)
        activity = {"session_id": message["session_id"], "user_id": user, "person_id": person,
                    "at": now.isoformat(), "status": "pending"}
        state = self.store.find("person_state", person) if person else None
        if (state and state["status"] == "准备睡觉" and not state.get("elsewhere")
                and self.engine.time(state["said_at"]) < now < self.engine.time(state["expires_at"])):
            state["elsewhere"] = {**activity, "kind": "sleep", "public": state["session_id"] == message["session_id"]}
            with self.store.db:
                self.store.put("person_state", state)
        streams = await self.living.ctx.chat.get_all_streams(platform="all_platforms")
        for stream in streams:
            if (stream.get("group_id") or stream.get("is_group_session")
                    or str(stream.get("user_id", "")) != user or stream.get("platform") != message.get("platform")
                    or (stream.get("account_id") and message.get("account_id") and stream["account_id"] != message["account_id"])):
                continue
            recent = receipts.context(stream["stream_id"], now)
            if not recent:
                continue
            row = self.store.get("share_receipt", recent[0]["id"])
            if (row.get("outcome") != "实际已发送" or row.get("followup", "waiting") != "waiting"
                    or row.get("observed_at") or row.get("elsewhere") or row.get("record_id", "").startswith("elsewhere:")):
                continue
            row["elsewhere"] = {**activity, "kind": "unanswered", "public": False}
            with self.store.db:
                self.store.put("share_receipt", row)

    def opportunities(self, session, user, now):
        if not self.living.config.proactive.group_enabled:
            return []
        result = []
        for category in ("person_state", "share_receipt"):
            for row in self.store.all(category):
                activity = row.get("elsewhere", {})
                if (activity.get("status") != "pending" or activity["session_id"] != session
                        or activity["user_id"] != user
                        or not timedelta() <= now - self.engine.time(activity["at"]) < timedelta(minutes=30)):
                    continue
                if category == "share_receipt" and (row.get("observed_at") or row.get("followup", "waiting") != "waiting"):
                    continue
                if category == "person_state" and self.engine.time(row["expires_at"]) <= now:
                    continue
                result.append((category, row))
        return result

    def encounter_context(self, session, user, now, group, *, offer=True):
        if not self.living.config.proactive.enabled or self.living.sleeping(now) or self.living.quiet_sleep(now, session):
            return []
        sources = self.opportunities(session, user, now) if group and offer else []
        if sources:
            public_sleep = any(row["elsewhere"].get("kind") == "sleep" and row["elsewhere"].get("public") for _, row in sources)
            hopeful = any(row.get("expectation") in {"想听回应", "想被安慰"} for _, row in sources)
            return [{"stage": "群里遇见", "user_id": user,
                     "observation": "这个人先前在本群说去睡了，现在又在群里发言" if public_sleep else "刚在群里遇见这个人，可以顺势打个招呼",
                     "intimacy": self.living.intimacy(session, user),
                     "guide": ("见到这个人有些亲切，可以比平时暖一点。只聊群里眼前的话题。" if hopeful else
                               "结合当前话题决定是否轻轻接一句，也可以沉默；公开表达围绕眼前的群聊。")}]
        person = self.living.person_key(session, user)
        incoming = self.living.receipts.incoming.get((session, user))
        for row in reversed(self.store.all("share_receipt")):
            if row.get("mode") != "群聊接话" or not person or row.get("encounter_person") != person:
                continue
            if group and row["session"] != session:
                continue
            if not timedelta() <= now - self.engine.time(row["created"]) < timedelta(hours=2):
                continue
            if (not offer and row["outcome"] == "MaiBot 已受理" and row["session"] == session
                    and incoming and self.engine.time(incoming["at"]) <= self.engine.time(row["created"])):
                return [{"stage":"本轮群聊", "user_id":user, "guide":row["topic"]}]
            if (row.get("sent_at") and row.get("sent_text") and incoming
                    and self.engine.time(incoming["at"]) > self.living.receipts.time(row["sent_at"], now.tzinfo)):
                return [{"stage":"接着聊", "user_id":user, "said":row["sent_text"][:300],
                         "guide":"这是之前在共同群里实际说过的话。判断当前发言是否在回应它；相关就在当前聊天接着说，换话题就聊新话题。"}]
        return []

    def offered_context(self, session, user, now, included):
        self.offered[session] = [(category, row["id"]) for category, row in self.opportunities(session, user, now)] if included else []

    def observe_planner(self, session, items, now):
        sources = self.offered.get(session, [])
        if not sources:
            return
        calls = {item["tool_call"]["call_id"]: "reply" for item in items
                 if item.get("item_type") == "FunctionCallItem" and item.get("tool_call", {}).get("func_name") == "reply"}
        if not calls and any(item.get("item_type") == "FunctionCallItem" and item.get("tool_call", {}).get("func_name") != "stop" for item in items):
            return
        self.offered.pop(session, None)
        activity = None
        with self.store.db:
            for category, key in sources:
                row = self.store.get(category, key)
                activity = row["elsewhere"]
                activity.update(status="handled" if calls else "silent", decided_at=now.isoformat())
                self.store.put(category, row)
            if calls:
                self.store.put("share_receipt", {"id":"encounter:"+uuid4().hex, "session":session, "created":now.isoformat(),
                    "mode":"群聊接话", "outcome":"MaiBot 已受理", "delivery":"等待本轮群聊回复回执", "calls":calls,
                    "encounter_person":self.living.person_key(session, activity["user_id"]), "encounter_user":activity["user_id"],
                    "topic":"本轮在群里遇见对方，结合当前话题自然接话。公开表达围绕眼前群聊，亲密程度沿用当前人物关系。"})
