"""随起床和睡前安排产生自然问候候选。"""

import json
import re
from datetime import timedelta
from ..integrations.host import query
from .scenes import imagined_contact, usable_experience


def says_goodnight(text):
    return re.search(r"(?:^|[，,。！!\s])(?:那|好啦|嗯|麦麦|你|我也|我先|我)?(?:晚安|去睡吧|去睡了|先聊到这里|早点睡吧|睡觉了)(?:啦|了|呀|哦|吧|哈|安|麦麦)*[。！!～~，,\s]*$", text.strip())


class Greetings:
    def __init__(self, living):
        self.living = living
        self.engine = living.engine
        self.store = self.engine.store
        self.replies = {}

    def night(self, now):
        cfg = self.living.config.life
        if not (cfg.enabled and cfg.autonomous and cfg.schedule_enabled and cfg.sleep_defer_enabled):
            return None
        start, _ = self.living.sleep_window(now)
        if now < start - timedelta(minutes=max(3, cfg.sleep_defer_minutes)):
            return None
        return start.isoformat()

    def chats(self, now):
        night = self.night(now)
        row = self.store.find("runtime", "sleep_chat") if night else None
        return row if row and row["night"] == night else {"id": "sleep_chat", "night": night, "sessions": {}}

    def received(self, session, text, now):
        if not self.night(now) or self.living.sleeping(now) or self.living.awake_until(now):
            return
        row = self.chats(now)
        sessions = row["sessions"]
        sessions.pop(session, None)
        sessions[session] = {"at": now.isoformat(), "bye": bool(says_goodnight(text))}
        if len(sessions) > 16:
            del sessions[next(iter(sessions))]
        if now >= self.engine.time(row["night"]):
            row["deferred"] = session
        else:
            row.pop("deferred", None)
        with self.store.db:
            self.store.put("runtime", row)
            # 回家路上已经排好自动睡眠，保留原行程，到家先放下东西再判断是否入睡。
            current = self.engine.current(now)
            if current and current.get("activity_id"):
                plan = self.store.find("plan", current["activity_id"])
                if (plan and plan.get("sleep_deadline") and plan["autonomous"] and plan["status"] == "scheduled"
                        and plan["kind"] == "sleep" and self.active(self.engine.time(plan["start"]))):
                    plan.pop("sleep_deadline")
                    end = min(self.engine.time(plan["end"]), self.engine.time(plan["start"]) + timedelta(minutes=1))
                    plan.update(kind="rest", title="放下东西准备休息", motivation="准备睡觉", end=end.isoformat())
                    if plan.get("decision"):
                        plan["decision"].update(title=plan["title"], minutes=1, reason=plan["motivation"])
                    self.store.put("plan", plan)

    def planned(self, session, items, now, group):
        if not self.night(now) or self.living.sleeping(now) or self.living.awake_until(now):
            return
        calls = [i["tool_call"] for i in items if i.get("item_type") == "FunctionCallItem"]
        self.replies = {key: value for key, value in self.replies.items() if now - value[1] < timedelta(minutes=3)}
        for call in calls:
            if call["func_name"] == "reply" and call.get("call_id"):
                self.replies[session] = (call["call_id"], now, group)
        if any(c["func_name"] in {"wait", "stop"} for c in calls) and session not in self.replies:
            self.close_chat(session, now)

    def close_chat(self, session, now):
        row = self.chats(now)
        chat = row["sessions"].get(session)
        if chat and chat["bye"]:
            del row["sessions"][session]
            with self.store.db:
                self.store.put("runtime", row)

    def sent(self, session, text, now):
        reply = self.replies.get(session)
        if not reply or now - reply[1] >= timedelta(minutes=3) or self.living.receipts.turn.get(session):
            return
        if reply[2]:
            self.received(session, text, now)
        elif says_goodnight(text):
            row = self.chats(now)
            chat = row["sessions"].get(session)
            if chat and self.engine.time(chat["at"]) <= reply[1]:
                chat["bye"] = True
                with self.store.db:
                    self.store.put("runtime", row)

    def active(self, now):
        cfg = self.living.config.life
        row = self.chats(now)
        if not row["night"]:
            return None
        elapsed = (now - self.engine.time(row["night"])).total_seconds() / 60
        minutes = max(1, cfg.sleep_defer_minutes * (1 - max(0, elapsed) / cfg.sleep_defer_decay_minutes))
        for session, chat in reversed(row["sessions"].items()):
            if timedelta() <= now - self.engine.time(chat["at"]) < timedelta(minutes=minutes):
                return session
        return None

    def chatting_late(self, session, now):
        return self.living.sleep_window(now)[0] <= now and self.active(now) == session

    async def defer_sleep(self, now):
        """整轮回复落库后再睡，分段之间继续等待。"""
        if not self.night(now):
            self.replies.clear()
            return False
        for session, reply in list(self.replies.items()):
            call_id, at, _ = reply
            if now - at < timedelta(minutes=3):
                result = await query(self.living.ctx, "ToolRecord", filters={"session_id": session, "tool_id": call_id}, single_result=True)
                if not result or result.get("tool_name") != "reply":
                    return True
                if self.replies.get(session) != reply:
                    return True
                chat = self.chats(now)["sessions"].get(session)
                if chat and (self.engine.time(chat["at"]) <= at or reply[2]):
                    self.close_chat(session, now)
            self.replies.pop(session, None)
        row = self.chats(now)
        active = self.active(now)
        if active:
            if row.get("deferred") != active:
                row["deferred"] = active
                with self.store.db:
                    self.store.put("runtime", row)
            return True
        session = row.get("deferred")
        cfg = self.living.config
        if not (session in row["sessions"] and cfg.life.sleep_defer_notify and cfg.proactive.enabled
                and cfg.proactive.natural_greetings and not row["sessions"][session]["bye"]):
            return False
        if now - self.engine.time(row["sessions"][session]["at"]) > timedelta(minutes=cfg.life.sleep_defer_minutes + 3):
            return False
        if not row.get("notified"):
            row["notified"] = now.isoformat()
            with self.store.db:
                self.store.put("runtime", row)
            await self.living.share(now, bedtime_chat=session)
        elif now - self.engine.time(row["notified"]) >= timedelta(minutes=3):
            return False
        else:
            await self.living.receipts.refresh(now, session)
        return bool(self.active(now)) or any(
            r["session"] == session and r.get("greeting_kind") == "晚安" and r["outcome"] == "MaiBot 已受理"
            for r in self.store.all("share_receipt"))

    def main_wake(self, now):
        """早安和洗漱共用本次作息的实际睡眠，午睡不按新的一天处理。"""
        cfg = self.living.config.life
        wake = now.replace(hour=cfg.wake_hour, minute=0, second=0, microsecond=0)
        if not cfg.schedule_enabled or not wake <= now < wake + timedelta(hours=1):
            return None
        start = self.living.sleep_window(wake - timedelta(seconds=1))[0]
        recovered = self.store.find("runtime", "offline_sleep")
        seconds, end = 0, start
        if recovered and start <= self.engine.time(recovered["start"]) <= self.engine.time(recovered["end"]) <= now:
            seconds = recovered["seconds"]
            end = self.engine.time(recovered["end"])
        for plan in self.store.all("plan", omit=("changes",)):
            if plan["kind"] != "sleep" or plan["status"] not in {"completed", "cancelled"}:
                continue
            last = self.engine.time(plan.get("last_active_at") or plan["end"])
            if start < last <= now and plan.get("elapsed_seconds"):
                seconds += min(plan["elapsed_seconds"], (last - start).total_seconds())
                end = max(end, last)
        return end if seconds >= 3 * 3600 and end >= wake else None

    def window(self, now):
        life = self.living.config.life
        if not (self.living.config.proactive.natural_greetings and life.schedule_enabled):
            return None
        if self.living.sleeping(now) or self.living.awake_until(now):
            return None
        if end := self.main_wake(now):
            return {"kind": "早安", "until": end + timedelta(hours=1), "reason": "到了平时起床的时间"}
        plans = self.store.plans_in("scheduled")
        starts = [self.engine.time(p["start"]) for p in plans if p["kind"] == "sleep"
                  and p["status"] == "scheduled" and now < self.engine.time(p["start"]) <= now + timedelta(hours=24)
                  and self.engine.time(p["end"]) - self.engine.time(p["start"]) >= timedelta(hours=3)]
        bedtime = min(starts) if starts else self.living.bedtime(now) if life.autonomous else None
        if bedtime and timedelta() < bedtime - now <= timedelta(minutes=20) and not self.active(now):
            crossing = any(p["status"] in {"scheduled", "active"} and p["kind"] != "sleep"
                           and self.engine.time(p["start"]) <= bedtime < self.engine.time(p["end"]) for p in plans)
            if not crossing:
                return {"kind": "晚安", "until": bedtime, "reason": "手边的活动即将收尾，准备按作息休息"}
        return None

    def greeting_hint(self, session, now, kind, previous):
        """问候可以只是一句招呼。素材限定为这个聊天可见的日常。"""
        note = f"像平常一样跟对方说{kind}，一句招呼也好。最多带一件小事，别翻旧话题逐个追问。分清彼此的经历，不临时约见面。天气和行程只用这次给出的近况。"
        recent = " ".join(previous)
        hints = []
        if kind == "早安" and not re.search(r"打算|安排|计划|准备去|点去|今天要|待会|等会|一会儿去", recent):
            plans = [r for r in self.store.plans_in("scheduled") if self.engine.visible(r, session)
                     and r["kind"] not in {"travel", "sleep", "diary"} and not r.get("participants")
                     and now < self.engine.time(r["start"]) and self.engine.time(r["start"]).date() == now.date()
                     and not imagined_contact(r["title"])]
            if plans:
                hints.append("今天打算" + min(plans, key=lambda p: p["start"])["title"][:50])
        if kind == "早安" and not re.search(r"天气|下[雨雪]|气温|晴天|多云", recent):
            weather = self.living.world.cached_weather(now)
            if weather and not weather.get("stale") and weather.get("label"):
                hints.append("眼下天气" + weather["label"][:16])
        event = next((r for r in self.store.recent_life(session) if r.get("share_point") and usable_experience(r)
                      and timedelta() <= now - self.engine.time(r["occurred_at"]) < timedelta(hours=24)), None)
        if event:
            day = "今天" if self.engine.time(event["occurred_at"]).date() == now.date() else "昨天"
            hints.append(day + "的小事：" + event["share_point"][:72])
        if kind == "早安" and not any(h.startswith("眼下天气") for h in hints):
            note += "这次不聊天气。"
        if previous:
            if kind == "早安" and re.search(r"眯|被窝|赖床|刚起|刚醒|醒了|起床|洗漱|再睡", recent):
                note += "这次略过起床过程和睡醒感受。"
            note += "避免重复这些开场：" + " / ".join(t.replace("\n", " ")[:16].rstrip("。") for t in previous) + "。"
        if hints:
            note += "有感触再挑一件说：" + "；".join(hints) + "。"
        return note

    async def candidate(self, session, now, window):
        streams = await self.living.ctx.chat.get_all_streams(platform="all_platforms")
        stream = next((s for s in streams if s["stream_id"] == session), None)
        if not stream:
            return None
        group = bool(stream.get("group_id"))
        if group and window["kind"] == "早安":
            return None
        profiles = [p for p in self.store.all("profile") if p["session_id"] == session and p["user_id"]
                    and self.living.intimacy(session, p["user_id"]) >= 2]
        if not group and not profiles:
            return None
        messages = await query(self.living.ctx, "Messages", filters={"session_id": session, "is_command": False},
                                                order_by="-timestamp", limit=30)
        recent = [m for m in messages or [] if timedelta() <= now - self.engine.time(m["timestamp"]) <= timedelta(hours=36)]
        if group:
            if not any((m.get("is_mentioned") or m.get("is_at"))
                       and now - self.engine.time(m["timestamp"]) <= timedelta(minutes=30) for m in recent):
                return None
            target = session
        else:
            profile = next((p for p in profiles if any(str(m["user_id"]) == str(p["user_id"]) for m in recent)), None)
            if not profile:
                return None
            target = profile.get("person_id") or f"{stream['platform']}:{profile['user_id']}"
        key = f"{target}:{now.date().isoformat()}:{window['kind']}"
        receipts = self.store.all("share_receipt")
        if any(row.get("greeting_key") == key and (row.get("sent_at") or row["outcome"] in {"MaiBot 已受理", "生成中"}) for row in receipts):
            return None
        if window["kind"] == "晚安" and any(r["session"] == session and r.get("greeting_kind") == "晚安"
                                           and r.get("sent_at") and now - self.engine.time(r["sent_at"]) < timedelta(hours=3)
                                           for r in receipts):
            return None
        words = "早安|早上好" if window["kind"] == "早安" else "晚安"
        if any(now - self.engine.time(m["timestamp"]) < timedelta(hours=3)
               and re.search(rf"(?:^|[，。！!？?～~\s])(?:{words})[啦呀啊哦哟喔喽咯]?(?=$|[，。！!？?～~\s])", (m.get("processed_plain_text") or "").strip()) for m in recent):
            return None
        previous = sorted((row for row in receipts if row.get("greeting_kind") == window["kind"]
                           and row["session"] == session and row.get("sent_at") and row.get("sent_text")),
                          key=lambda row: row["sent_at"], reverse=True)[:3]
        hint = ""
        if not group:
            hint = self.greeting_hint(session, now, window["kind"], [r["sent_text"][:65] for r in previous])
        intent = f"现在是{now.isoformat(timespec='minutes')}。{window['reason']}。"
        if self.living.config.proactive.mode == "主动表达":
            intent += f"向对方自然说{window['kind']}，一两句话就好。"
            if not group:
                last = next((m for m in recent if str(m["user_id"]) == str(profile["user_id"]) and m.get("processed_plain_text")), None)
                if last and now - self.engine.time(last["timestamp"]) < timedelta(days=1):
                    intent += f"对方在{self.engine.time(last['timestamp']):%m-%d %H:%M}说过{json.dumps(last['processed_plain_text'][:72], ensure_ascii=False)}。"
        else:
            context = [{"时间": f"{self.engine.time(m['timestamp']):%m-%d %H:%M}",
                        "人物": m["user_nickname"], "内容": (m.get("processed_plain_text") or "")[:120]}
                       for m in reversed(recent[:6])]
            intent += (f"现在有一个自然说{window['kind']}的机会，窗口截止 {window['until'].isoformat()}。"
                       "结合关系和最近聊天判断是否想开口。上次分享没回也可以问候。窗口已过、这次已问候过、对方刚说要休息或想沉默就调用 stop。"
                       f"最近聊天：{json.dumps(context, ensure_ascii=False)}。")
        intent += hint + "历史约定交给单独的到点提醒。"
        if window["kind"] == "晚安":
            intent = "自己困了可以说先去睡，对方也困了就互道晚安。对方还在忙时顺着话题道别，熟人之间偶尔关心一句就好。" + intent
        return {"key": key, "kind": window["kind"], "until": window["until"].isoformat(), "intent": intent, "hint": hint,
                "peer": "" if group else str(profile["user_id"])}
