"""自主活动与主动交流，复用 MaiBot 模型和发言机制。"""

import asyncio
import time
import json
import math
import re
import hashlib
import random
from uuid import uuid4
from collections import defaultdict, deque
from datetime import datetime, timedelta

from ..integrations.host import query, send_details
from ..config import MaiWeaveConfig
from ..core.engine import LifeEngine
from ..core.models import SHARE_REPLY_PAUSE, ActivityChoice, PlanInput
from ..core.wallet import FoodUnavailable, meal_provided
from . import circle
from .anniversaries import Anniversaries
from .greetings import Greetings, says_goodnight
from .rhythm import matches
from .scenes import (CHAT_BOUNDARY, EVENTS, HOME_NAMES, imagined_contact, local_detail, lookup_target, meal_here,
                     planning_effects, planning_preferences, recent_checks, same_stories, sharing_voice, split_trip, story_context,
                     story_words, topic_terms, usable_experience)
from .presence import Presence
from ..core.models import tool_plan
from ..integrations.usage import generate
from ..integrations.memory import share_deadline
from ..integrations.chat_context import brief, matching_moments, select_fields
from ..integrations.share_receipts import ShareReceipts, short_reply
from ..integrations.life_images import only_picture


def in_hours(hour: int, start: int, end: int) -> bool:
    return start <= hour < end if start < end else hour >= start or hour < end


def next_bedtime(config, now):
    """返回当前清醒时段之后的入睡时间，包含跨午夜作息。"""
    if not config.schedule_enabled or in_hours(now.hour, config.sleep_hour, config.wake_hour):
        return None
    start = now.replace(hour=config.sleep_hour, minute=0, second=0, microsecond=0)
    return start if start > now else start + timedelta(days=1)


class UnavailableActivity(ValueError):
    """模型选了现实聊天或排班才能完成的事。"""


class Living:
    share_memory_seconds = 5

    def __init__(self, engine: LifeEngine, context, config: MaiWeaveConfig, spatial, rhythm, world, continuity, memory):
        self.engine = engine
        self.ctx = context
        self.config = config
        self.spatial, self.rhythm, self.world = spatial, rhythm, world
        self.memory = memory
        self.memory_failures = 0
        self.memory_retry_at = 0
        self.continuity = continuity
        self.share_decisions = deque(maxlen=10)
        self.receipts = ShareReceipts(engine.store, context, engine, config)
        self.greetings = Greetings(self)
        self.presence = Presence(self)

    def person_key(self, session, user):
        identity = self.engine.store.find("identity", f"{session}:{user}")
        if identity:
            return identity["person_id"]
        profile = next((p for p in self.engine.store.all("profile")
                        if p["session_id"] == session and p["user_id"] == user and p.get("person_id")), {})
        return profile.get("person_id", "")

    def relationship_profiles(self, session, user, person_id=""):
        identity = person_id or self.person_key(session, user)
        profiles = [p for p in self.engine.store.all("profile") if
                    (identity and p.get("person_id") == identity) or
                    ((not identity or not p.get("person_id")) and p["session_id"] == session and p["user_id"] == user)]
        return identity, profiles

    def intimacy(self, session, user, *, person_id=""):
        identity, profiles = self.relationship_profiles(session, user, person_id)
        profile = next((p for p in profiles if p.get("intimacy_mode") == "manual"), profiles[0] if profiles else {})
        level = profile.get("intimacy", 0)
        if profile.get("intimacy_mode") != "manual":
            sessions = {session, *(p["session_id"] for p in profiles)}
            sessions.update(i["session_id"] for i in self.engine.store.all("identity") if identity and i["person_id"] == identity)
            score = max((self.engine.relationship(stream, user)["closeness"] for stream in sessions), default=0)
            level = max(level, 3 if score >= 80 else 2 if score >= 50 else 1 if score >= 20 else 0)
        return level

    def sleeping(self, now):
        config = self.config.life
        if not (config.enabled and config.schedule_enabled) or self.awake_until(now):
            return False
        current = self.engine.current(now)
        if current:
            return current["kind"] == "sleep"
        wake = self.engine.store.find("runtime", "awakening")
        return bool(wake and wake.get("sleep_end") and self.engine.time(wake["sleep_end"]) > now)

    def quiet_sleep(self, now, session=None):
        """按实际睡眠状态和作息设置决定本轮聊天静默。"""
        config = self.config.life
        farewell = self.farewell(now)
        if farewell and session is not None and session != farewell["farewell_session"]:
            return True
        return self.sleeping(now) and (config.nap_quiet or in_hours(now.hour, config.sleep_hour, config.wake_hour))

    def sleep_until(self, now):
        """返回当前有效睡眠的预计结束时间。"""
        if not self.sleeping(now):
            return None
        current = self.engine.current(now)
        if current:
            return current["end"]
        return self.engine.store.get("runtime", "awakening")["sleep_end"]

    def proactive_pause(self, now):
        """查询生活状态导致的主动交流暂停原因。"""
        farewell = self.farewell(now)
        if farewell:
            return {"reason": "farewell", "message": "正在道晚安，随后继续睡觉", "until": farewell["until"]}
        current = self.engine.current(now)
        if self.sleeping(now):
            return {"reason": "sleeping", "message": "正在睡觉", "until": self.sleep_until(now)}
        if current and current["kind"] in {"sleep", "work", "study"}:
            return {"reason": "sleeping" if current["kind"] == "sleep" else "busy",
                    "message": "正在" + current["title"], "until": current["end"]}
        return None

    def resume_sleep(self, now):
        wake = self.engine.store.find("runtime", "awakening")
        if not wake or not wake.get("sleep_end") or self.awake_until(now) or self.engine.current(now):
            return
        end = min(self.engine.time(wake["sleep_end"]), now + timedelta(minutes=self.engine.free_minutes(now)))
        if end <= now:
            return
        self.spatial.schedule(PlanInput(title="继续睡觉", kind="sleep", start=now.isoformat(), end=end.isoformat(),
                                       location=wake["sleep_location"]), "", now, autonomous=True, sleep_deadline=wake.get("sleep_deadline", ""))

    def check_influence(self, session, user, plans):
        level = self.intimacy(session, user)
        permitted = {0: set(), 1: {"leisure", "rest"}, 2: {"leisure", "rest", "study", "work", "diary"}, 3: {"leisure", "rest", "study", "work", "diary", "sleep"}}[level]
        plans = [self.engine.store.get("plan", p["activity_id"]) if p.get("activity_id") else p for p in plans]
        if any(p["autonomous"] and p["kind"] not in permitted for p in plans):
            raise ValueError("当前关系优先在空闲时间安排陪伴，请选择活动结束后的时间")

    def awake_until(self, now):
        record = self.engine.store.find("runtime", "awakening")
        return self.engine.time(record["until"]) if record and self.engine.time(record["until"]) > now else None

    def farewell(self, now):
        """临时陪伴结束前，为当前聊天保留一轮告别。"""
        if not (self.config.life.enabled and self.config.life.schedule_enabled):
            return None
        row = self.engine.store.find("runtime", "awakening")
        return row if row and row.get("farewell_session") and self.awake_until(now) else None

    def finish_farewell(self, now):
        row = self.farewell(now)
        if row:
            with self.engine.store.db:
                self.engine.store.put("runtime", {**row, "until": now.isoformat(), "reason": "已结束告别，继续睡觉"})
            self.resume_sleep(now)

    def observe_farewell(self, session, items, now):
        row = self.farewell(now)
        if not row or row["farewell_session"] != session:
            return
        calls = {item["tool_call"]["call_id"]: item["tool_call"]["func_name"] for item in items
                 if item.get("item_type") == "FunctionCallItem"}
        # 宿主还会从正文解析工具。此时保留告别时段，让后续回复和分段发送完成。
        has_body = any(item.get("item_type") == "AssistantMessageItem" and
                       any(part.get("text", "").strip() for part in item.get("parts", [])) for item in items)
        if not calls and not has_body and not row.get("farewell_calls"):
            self.finish_farewell(now)
        elif any(name in {"reply", "send_emoji", "stop", "wait"} for name in calls.values()):
            with self.engine.store.db:
                self.engine.store.put("runtime", {**row, "farewell_calls": calls})

    async def refresh_farewell(self, now):
        """整轮工具执行完毕后续睡，分段消息共用同一条工具回执。"""
        row = self.farewell(now)
        if not row or not row.get("farewell_calls"):
            return
        for call_id, name in row["farewell_calls"].items():
            try:
                result = await query(self.ctx, "ToolRecord", filters={"session_id": row["farewell_session"], "tool_id": call_id}, single_result=True)
            except (RuntimeError, OSError, TimeoutError) as error:
                self.ctx.logger.warning("道别回执查询失败，下轮继续核对：%s", error)
                return
            if not result or result.get("tool_name") != name:
                return
        current = self.farewell(now)
        if current == row:
            self.finish_farewell(now)

    def sleep_window(self, at):
        """返回该时刻所在或即将开始的作息窗口。"""
        cfg = self.config.life
        start = at.replace(hour=cfg.sleep_hour, minute=0, second=0, microsecond=0)
        if cfg.sleep_hour >= cfg.wake_hour and at.hour < cfg.wake_hour:
            start -= timedelta(days=1)
        end = start.replace(hour=cfg.wake_hour)
        if end <= start:
            end += timedelta(days=1)
        if end <= at:
            start += timedelta(days=1)
            end += timedelta(days=1)
        return start, end

    def sync_sleep_schedule(self, now):
        """作息修改后调整自动睡眠，并整理旧版本积累的夜间安排。"""
        store, engine = self.engine.store, self.engine
        hours = [self.config.life.sleep_hour, self.config.life.wake_hour]
        previous = store.find("runtime", "sleep_hours")
        changed = previous is not None and previous["hours"] != hours
        plans = [p for p in store.plans_in("scheduled", "active", "paused", "blocked") if p["autonomous"] and p["kind"] == "sleep"
                 and p["status"] in {"scheduled", "active", "paused", "blocked"}
                 and (p.get("sleep_deadline") or p["motivation"] in {"按习惯休息，恢复精力", "回到住处后按作息休息"})]
        seen = set()
        with store.db:
            if changed and not self.greetings.chats(now)["sessions"]:
                store.delete("runtime", "sleep_chat")
            for plan in sorted(plans, key=lambda p: (p["status"] != "active", p["created_at"])):
                start, end = self.sleep_window(engine.time(plan["created_at"]))
                deadline = end if changed or not plan.get("sleep_deadline") else engine.time(plan["sleep_deadline"])
                duplicate = deadline.isoformat() in seen
                if duplicate or deadline <= now or (plan["status"] == "active" and changed and not start <= now < end):
                    engine.transition(plan["id"], "cancel", plan["session_id"], now)
                    continue
                seen.add(deadline.isoformat())
                plan["sleep_deadline"] = deadline.isoformat()
                if changed:
                    plan["changes"].append({"at": now.isoformat(), "action": "调整作息", "reason": "按新的入睡和起床时间安排"})
                    stop = deadline
                    if plan["status"] == "active":
                        fixed = sorted((x for x in store.all("plan") if not x.get("activity_id") and x["id"] != plan["id"]
                                        and x["status"] in {"scheduled", "active"} and not x.get("flexible", x["autonomous"])
                                        and engine.time(x["start"]) > now), key=lambda x: engine.time(x["start"]))
                        if fixed:
                            onward = self.spatial.route(plan["location"], fixed[0]["location"])["minutes"] if fixed[0]["location"] else 0
                            stop = min(stop, engine.time(fixed[0]["start"]) - timedelta(minutes=onward))
                        if stop <= now:
                            engine.transition(plan["id"], "cancel", plan["session_id"], now)
                            continue
                    plan["end"] = stop.isoformat()
                    if plan["status"] != "active":
                        plan.update(start=max(now, start).isoformat(), status="scheduled")
                store.put("plan", plan)
            if changed:
                store.delete("runtime", "sleep_skip")
                awakening = store.find("runtime", "awakening")
                if awakening and awakening.get("sleep_deadline"):
                    start, end = self.sleep_window(now)
                    if start <= now < end:
                        awakening.update(sleep_end=end.isoformat(), sleep_deadline=end.isoformat())
                        store.put("runtime", awakening)
                    else:
                        store.delete("runtime", "awakening")
            store.put("runtime", {"id": "sleep_hours", "hours": hours})
        if plans or changed:
            self.spatial.reconcile(now)

    def offline_sleep_windows(self, now):
        """按作息找出离线期间可以补算睡眠的时段。"""
        cursor = self.engine.time(self.engine.state()["updated_at"])
        for key in ("awakening", "sleep_skip", "busy"):
            record = self.engine.store.find("runtime", key)
            if record:
                cursor = max(cursor, self.engine.time(record["until"]))
        while cursor < now:
            start, end = self.sleep_window(cursor)
            if start >= now:
                break
            yield max(cursor, start), min(end, now)
            cursor = end

    def apply_schedule(self, now, *, resuming=False):
        """切换全天候模式时撤销自主睡眠，保留用户明确安排的日程。"""
        if not self.config.life.enabled:
            return
        if self.config.life.schedule_enabled:
            windows = self.offline_sleep_windows(now) if resuming and self.config.life.autonomous else ()
            self.engine.advance(now, sleep_windows=windows)
            self.sync_sleep_schedule(now)
            self.resume_sleep(now)
            return
        self.engine.advance(now)
        self.greetings.replies.clear()
        for plan in self.engine.store.plans_in("scheduled", "active", "paused", "blocked"):
            if plan["autonomous"] and plan["kind"] == "sleep" and plan["status"] in {"scheduled", "active", "paused", "blocked"}:
                self.engine.transition(plan["id"], "cancel", plan["session_id"], now)
        with self.engine.store.db:
            self.engine.store.delete("runtime", "awakening")
            self.engine.store.delete("runtime", "sleep_skip")
            self.engine.store.delete("runtime", "sleep_chat")
        self.spatial.reconcile(now)

    def wake(self, session, now, reason, user_id="", *, require_intimacy=True):
        config = self.config.life
        if not (config.enabled and config.schedule_enabled and config.wake_enabled):
            return False
        current = self.engine.current(now)
        if not self.sleeping(now) and not self.awake_until(now):
            return False
        if require_intimacy and self.intimacy(session, user_id) < 3:
            return False
        previous = self.engine.store.find("runtime", "awakening") or {}
        if current and current["kind"] == "sleep":
            previous = {"sleep_end": current["end"], "sleep_location": current["location"], "sleep_deadline": current.get("sleep_deadline", "")}
            self.engine.advance(now)
            self.spatial.transition(current["id"], "cancel", current["session_id"], now)
        if not self.awake_until(now):
            previous["woke_at"] = now.isoformat()
        previous.pop("farewell_session", None)
        previous.pop("farewell_calls", None)
        minutes = config.wake_minutes * (1 + self.intimacy(session, user_id) / 3)
        with self.engine.store.db:
            self.engine.store.delete("runtime", "sleep_skip")
            self.engine.store.put("runtime", {**previous, "id": "awakening", "until": (now + timedelta(minutes=minutes)).isoformat(),
                                             "reason": reason, "session_id": session, "user_id": user_id, "person_id": self.person_key(session, user_id)})
        self.ctx.logger.info("MaiWeave 已醒来，留出 %s 分钟聊天", minutes)
        return True

    def wake_for_private_turn(self, session, now, user_id=""):
        """每轮普通私聊按配置概率唤醒，沿用清醒和续睡状态。"""
        config = self.config.life
        if not config.wake_enabled or not config.private_wake_probability or not self.quiet_sleep(now):
            return False
        if random.random() * 100 < config.private_wake_probability:
            return self.wake(session, now, "收到私聊消息，醒来聊一会儿", user_id, require_intimacy=False)
        return False

    def wake_for_message(self, text, session, now, user_id=""):
        config = self.config.life
        if text.lstrip().startswith("/"):
            return False
        if not (config.enabled and config.schedule_enabled and config.wake_enabled):
            return False
        active = self.engine.store.find("runtime", "awakening")
        same_person = active and ((self.person_key(session, user_id) and active.get("person_id") == self.person_key(session, user_id)) or
                                  (not active.get("person_id") and active["session_id"] == session and active.get("user_id", "") == user_id))
        if self.awake_until(now) and same_person:
            if says_goodnight(text):
                with self.engine.store.db:
                    self.engine.store.put("runtime", {**active, "until": (now + timedelta(minutes=5)).isoformat(),
                                                     "farewell_session": session, "farewell_calls": {}, "reason": "正在道晚安，随后继续睡觉"})
                return True
            if text.strip():
                return self.wake(session, now, "正在继续聊天", user_id, require_intimacy=False)
        for clause in re.split(r"[。！？；\n]", text.casefold()):
            for word in config.wake_keywords:
                word = word.strip().casefold()
                if not word:
                    continue
                for match in re.finditer(re.escape(word), clause):
                    prefix = clause[:match.start()]
                    if re.search(r"(?:不再|并不|没有|没那么|不那么|不怎么|不太|不)$", prefix):
                        continue
                    if re.search(r"(?:现在|已经).*(?:好了|过去了|缓过来了)", clause):
                        continue
                    return self.wake(session, now, "聊天中表达了需要陪伴的心情", user_id)
        return False

    def adjust(self, now, reason="", unavailable_until=""):
        """环境和临时事件改变时，重排可变动安排并记录原因。"""
        if not self.config.continuity.adaptive_schedule:
            return []
        engine, store = self.engine, self.engine.store
        engine.advance(now)
        state = engine.state()
        if unavailable_until:
            if engine.time(unavailable_until) < now:
                raise ValueError("临时事件的结束时间请设为当前或未来的时间")
            with store.db:
                store.put("runtime", {"id": "busy", "until": engine.time(unavailable_until).isoformat(), "reason": reason})
        busy = store.find("runtime", "busy")
        if busy and engine.time(busy["until"]) > now:
            unavailable_until, reason = busy["until"], busy["reason"]
        weather = self.world.context(now)["weather"]
        bad_weather = weather and not weather["stale"] and not weather["outdoor_suitable"]
        until = engine.time(unavailable_until) if unavailable_until else now
        if until < now:
            raise ValueError("临时事件的结束时间请设为当前或未来的时间")
        changes = []
        for plan in store.plans_in("scheduled", "active"):
            if plan["kind"] == "travel":
                continue
            if engine.time(plan["start"]) > max(now + timedelta(hours=6), until):
                continue
            outdoor = bool(plan["location"] and self.spatial.place(plan["location"])["outdoor"])
            temporary = bool(unavailable_until and engine.time(plan["start"]) < until and engine.time(plan["end"]) > now)
            why = reason if temporary else (f"{weather['city']}当前{weather['label']}，调整室外活动" if bad_weather and outdoor else
                  ("精力不足，先恢复体力" if state["energy"] < 25 and plan["kind"] in {"work", "study", "leisure"} else
                   ("压力较高，暂缓高负荷活动" if state["stress"] >= 70 and plan["kind"] in {"work", "study"} else "")))
            if not why:
                with store.db:
                    store.delete("schedule_notice", plan["id"])
                continue
            if plan["participants"] or not plan.get("flexible", plan["autonomous"]):
                with store.db:
                    store.put("schedule_notice", {"id": plan["id"], "session_id": plan["session_id"], "title": plan["title"], "reason": why, "at": now.isoformat()})
                continue
            before = {k: plan[k] for k in ("title", "start", "end", "kind", "location")}
            duration = engine.time(plan["end"]) - max(now, engine.time(plan["start"]))
            start = max(now, engine.time(plan["start"]), until)
            if not temporary:
                if plan.get("book_id") and bad_weather and outdoor and state["energy"] >= 25 and state["stress"] < 70:
                    plan["location"] = self.spatial.place("home")["name"]
                    note = store.find("book_note", plan["id"])
                    if note and note["status"] == "等待活动结束":
                        with store.db:
                            store.delete("book_note", plan["id"])
                else:
                    if plan.get("book_id"):
                        with store.db:
                            store.delete("book_note", plan["id"])
                    plan.update(pay=0, hourly_pay=0, cost=0, purchase_request="", groceries=0, food="")
                    plan.pop("shift_scene", None)
                    plan.pop("shift_retry_at", None)
                    plan.update(title="室内休息" if state["energy"] < 25 or state["stress"] >= 70 else "室内休闲",
                                kind="rest" if state["energy"] < 25 or state["stress"] >= 70 else "leisure",
                                location=self.spatial.place("home")["name"], goal_id="", goal_step_id="", book_id="", continuation_id="", research_query="")
                start += timedelta(minutes=self.spatial.route(state["location"], plan["location"])["minutes"])
            plan.update(start=start.isoformat(), end=(start + duration).isoformat(), status="scheduled", motivation=why)
            plan["changes"].append({"at": now.isoformat(), "action": "动态调整", "before": before, "reason": why})
            change = {"id": uuid4().hex, "session_id": plan["session_id"], "plan_id": plan["id"],
                      "title": plan["title"], "reason": why, "before": before, "at": now.isoformat()}
            with store.db:
                store.put("plan", plan)
                store.put("adjustment", change)
                store.delete("schedule_notice", plan["id"])
            changes.append(change)
        self.spatial.reconcile(now)
        with store.db:
            for notice in store.all("schedule_notice"):
                plan = store.get("plan", notice["id"])
                if plan["status"] not in {"active", "scheduled", "blocked"}:
                    store.delete("schedule_notice", notice["id"])
        return changes

    def bedtime(self, now):
        return next_bedtime(self.config.life, now)

    def activity_balance(self, now):
        """汇总今天实际进行的活动，以及最近连续的生活节奏。"""
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        plans = sorted((p for p in self.engine.store.all("plan", omit=("changes",))
                        if p.get("elapsed_seconds", 0) > 0 and self.engine.time(p["start"]) <= now),
                       key=lambda p: self.engine.time(p["end"]))
        totals = {}
        recent = []
        for plan in plans:
            activity = "阅读" if self.is_reading(plan) else plan.get("activity_label") or {"sleep":"睡眠", "cook":"做饭", "meal":"用餐", "work":"工作", "study":"学习", "leisure":"休闲", "travel":"出行", "rest":"休息", "social":"社交", "diary":"写日记"}[plan["kind"]]
            seconds = min(plan["elapsed_seconds"], max(0, (min(now, self.engine.time(plan["end"])) - max(start, self.engine.time(plan["start"]))).total_seconds()))
            seconds = plan.get("elapsed_days", {}).get(now.date().isoformat(), 0) if "elapsed_days" in plan else seconds
            if seconds:
                item = totals.setdefault(activity, {"activity": activity, "minutes": 0, "sessions": 0})
                item["minutes"] += seconds / 60
                item["sessions"] += 1
            if plan["status"] == "completed" and plan["kind"] != "travel":
                recent.append({"activity": activity, "title": local_detail(plan["title"]) if plan["simulation"] else plan["title"], "end": plan["end"],
                               "minutes": round(plan["elapsed_seconds"] / 60)})
        consecutive = 0
        for item in reversed(recent):
            if item["activity"] != recent[-1]["activity"]:
                break
            consecutive += 1
        return {"day": now.date().isoformat(), "totals": [{**r, "minutes": round(r["minutes"])} for r in totals.values()],
                "recent": recent[-8:], "consecutive": consecutive,
                "last_activity": recent[-1]["activity"] if recent else ""}

    def is_reading(self, plan):
        """按本次活动的书籍、名称和已保存类别识别阅读。"""
        if plan.get("book_id"):
            return True
        if plan.get("kind") not in {"leisure", "study"} or plan.get("research_query") or (
                plan.get("routine_id") and plan["kind"] == "study"):
            return False
        if plan["kind"] == "study":
            return ("《" in plan["title"] and self.reading_title(plan["title"])
                    or plan["title"] in {"阅读", "读书", "看书", "读几页书"} or plan.get("activity_label") == "阅读")
        return self.reading_title(plan["title"]) or self.reading_title(plan.get("activity_label", ""))

    def reading_allowance(self, now):
        """按今天已读时长和上次阅读时间，计算自主阅读可用分钟。"""
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        seconds = 0
        last_end = None
        for plan in self.engine.store.all("plan", omit=("changes",)):
            if not self.is_reading(plan) or plan.get("elapsed_seconds", 0) <= 0:
                continue
            began = self.engine.time(plan["start"])
            ended = self.engine.time(plan["end"]) if plan["status"] == "completed" else began + timedelta(seconds=plan["elapsed_seconds"])
            ended = min(now, self.engine.time(plan["last_active_at"]) if plan.get("last_active_at") else ended)
            seconds += (plan["elapsed_days"].get(now.date().isoformat(), 0) if "elapsed_days" in plan else
                        min(plan["elapsed_seconds"], max(0, (ended - max(start, began)).total_seconds())))
            last_end = max(last_end, ended) if last_end else ended
        books = self.config.books
        remaining = books.session_minutes if books.autonomous_minutes == -1 else max(0, books.autonomous_minutes - seconds / 60)
        next_at = last_end + timedelta(minutes=books.break_minutes) if last_end else None
        minutes = min(books.session_minutes, int(remaining)) if not next_at or now >= next_at else 0
        return {"read_minutes": round(seconds / 60), "daily_minutes": self.config.books.autonomous_minutes,
                "available_minutes": minutes if minutes >= 10 else 0,
                "next_at": next_at.isoformat() if next_at and next_at > now else None}

    def morning_routine(self, now, completed, state, free):
        """夜间睡眠结束后的第一个空档，给洗漱和早餐留时间。"""
        end = self.greetings.main_wake(now)
        if (not end or now - end >= timedelta(minutes=30)
                or any(p["kind"] != "sleep" and self.engine.time(p["end"]) > end for p in completed)):
            return None
        if free < 25 or state["hunger"] >= 65:
            return "起床，抓紧洗漱换衣服", 5
        weather = self.world.context(now)["weather"]
        current = weather["current"] if weather and not weather["stale"] else {}
        temperature = current.get("temperature_2m")
        if temperature is None:
            temperature = current.get("apparent_temperature")
        cold = temperature is not None and temperature <= 5
        if state["sleep_debt"] >= 2 or state["mood"] < -20 or cold:
            return "起床洗漱，换好衣服", 15
        if state["mood"] > 20:
            return "拉开窗帘，伸个懒腰再去洗漱", 12
        return "起床洗漱，换好衣服", 10

    def commitments(self, now):
        engine = self.engine
        return (p for p in engine.store.plans_in("scheduled", "active")
                if not p.get("activity_id") and not tool_plan(p) and engine.time(p["start"]) > now)

    def next_commitment(self, now):
        return min(self.commitments(now), key=lambda p: self.engine.time(p["start"]), default=None)

    def meal_offered(self, destination, now, completed):
        """供餐以已有的地点、班次和最近经历为准，不拿本次模型自己写的理由作依据。"""
        place = self.spatial.place(destination)
        evidence = [place.get("description", "")]
        for plan in completed:
            if self.engine.time(plan["end"]) < now - timedelta(hours=6):
                break
            if plan["session_id"] or plan["location"] != destination:
                continue
            if plan["kind"] == "meal" or plan.get("shift_meal"):
                break
            event = self.engine.store.find("experience", plan.get("experience_id", "")) or {}
            evidence.extend([plan["title"], event.get("summary", ""), event.get("details", {}).get("互动", "")])
        return any(meal_provided(line) for line in evidence)

    def activity_room(self, now, place, cost=0, pay=0):
        """沿已排路线留足每次出发时要付的钱，工钱在下班还债后才可用于下一程。"""
        engine, spatial = self.engine, self.spatial
        here = engine.state()["location"]
        place = place or here
        trip = spatial.travel_route(here, place, reserve=cost, quote=True)
        fare = sum(leg.get("fare", 0) for leg in trip["legs"])
        balance = engine.wallet.account()["balance"] - fare
        minutes = 720
        stops = [(engine.time(p["start"]), engine.time(p["end"]), p["location"],
                  p.get("pay", 0) if p["simulation"] and not p["participants"] else 0)
                 for p in self.commitments(now) if engine.time(p["start"]) <= now + timedelta(days=1)]
        if bedtime := self.bedtime(now):
            stops.append((bedtime, self.sleep_window(bedtime)[1], spatial.place("home")["name"], 0))
        owed = None
        reserved = spent = 0
        depart = now + timedelta(minutes=trip["minutes"])
        for index, (deadline, finish, destination, income) in enumerate(sorted(stops)):
            if pay:
                if owed is None:
                    owed = sum(r["owed"] for r in engine.store.all("money_request") if r["status"] == "借入")
                spent -= max(0, pay - owed)
                owed = max(0, owed - pay)
            destination = destination or place
            available = int((deadline - depart).total_seconds() / 60)
            budget = max(0, balance - spent - cost)
            onward = spatial.route(place, destination)
            price = sum(leg.get("fare", 0) for leg in onward["legs"])
            if price > budget:
                try:
                    alternate = spatial.route(place, destination, budget=budget)
                except ValueError:
                    pass
                else:
                    if alternate["minutes"] + (0 if index else 10) <= available:
                        onward = alternate
                        price = sum(leg.get("fare", 0) for leg in onward["legs"])
            if not index:
                minutes = available - onward["minutes"]
            spent += price
            reserved = max(reserved, spent)
            depart, place, pay = finish, destination, income
        return minutes, balance - reserved

    def simple_meal(self, now, completed):
        """连续选不出可行活动时，按现有余粮和下一段出行安排一顿简餐。"""
        engine = self.engine
        wallet, state = engine.wallet, engine.state()
        here = state["location"]
        home = self.spatial.place("home")["name"]
        stock = wallet.pantry()
        if stock.get("packed") or self.meal_offered(here, now, completed):
            minutes, _ = self.activity_room(now, here)
            if minutes >= 10:
                if not stock.get("packed"):
                    return ActivityChoice(kind="meal", location=here, minutes=min(minutes, 20), title="吃这里提供的饭",
                                          food="受招待", motivation="这里有现成的饭，趁现在有空吃点")
                return ActivityChoice(kind="meal", location=here, minutes=min(minutes, 20), title="吃带来的便当",
                                      food="吃便当", motivation="随身带了饭，趁现在有空吃掉")
        if stock["ready"] or stock["raw"]:
            place = here if self.spatial.place(here)["id"] == "kitchen" else home
            minutes, money = self.activity_room(now, place)
            if (money >= 0 or here == place) and minutes >= (10 if stock["ready"] else 20):
                ready = bool(stock["ready"])
                return ActivityChoice(kind="meal", location=place, minutes=min(minutes, 15 if ready else 25),
                                      title="热好留餐，坐下来吃" if ready else "用现有食材做一份简餐，趁热吃完",
                                      food="吃留餐" if ready else "现做现吃",
                                      motivation="肚子饿了，先吃家里做好的饭" if ready else "肚子饿了，家里还有食材")
        minutes, money = self.activity_room(now, here, 5)
        if minutes < 10:
            raise ValueError("预留出行时间后不足十分钟")
        price = wallet.meal_price(money, breakfast=now.hour < 10)
        if not price:
            wallet.need("就近买份简餐", wallet.account()["balance"] - money + 5, "", now)
            raise ValueError("眼下吃不上家里的饭，留好车费后不够买简餐")
        return ActivityChoice(kind="meal", location=here, minutes=min(minutes, 20), food="外食", cost=price,
                              title="就近买份简餐，坐下来吃", motivation="肚子饿了，先就近吃点现成的")

    async def choose_activity(self, now: datetime):
        engine, config = self.engine, self.config.life
        if not config.autonomous:
            return "自主安排已关闭"
        awake = self.awake_until(now) if config.schedule_enabled else None
        if awake:
            return f"陪伴中，保持清醒至 {awake:%H:%M}"
        current = engine.current(now)
        if current:
            return f"正在{current['title']}，预计 {engine.time(current['end']):%H:%M} 结束"
        if config.schedule_enabled and in_hours(now.hour, config.sleep_hour, config.wake_hour):
            skipped = engine.store.find("runtime", "sleep_skip")
            if skipped and engine.time(skipped["until"]) > now:
                return "本次夜间睡眠已取消"
            pending_sleep = next((p for p in engine.store.all("plan") if p.get("sleep_deadline")
                                  and p["status"] in {"scheduled", "paused", "blocked"}
                                  and engine.time(p["sleep_deadline"]) > now), None)
            if pending_sleep:
                if pending_sleep["status"] == "blocked":
                    return "暂缓睡觉，" + pending_sleep.get("blocking_reason", "需要调整回家路线")
                return "已有夜间睡眠安排，等待出行或前序活动结束"
            if await self.greetings.defer_sleep(now):
                return "还在聊天，聊完再睡"
        busy = engine.store.find("runtime", "busy")
        if busy and engine.time(busy["until"]) > now:
            return f"临时有事，预计 {engine.time(busy['until']):%H:%M} 结束"
        free = engine.free_minutes(now)
        if free < 10:
            return f"距离下一项安排只剩 {free} 分钟"
        state = engine.state()
        wallet = engine.wallet
        spending_note = wallet.planning_note(now)
        pantry = wallet.pantry()
        bedtime = self.bedtime(now)
        home = self.spatial.place("home")["name"]
        returning = bool(bedtime and (bedtime - now).total_seconds() / 60 <=
                         self.spatial.travel_route(state["location"], home, quote=True)["minutes"] + 10)
        signature = hashlib.sha256(json.dumps({
            "returning": returning,
            "day": now.date().isoformat(), "sleep": config.schedule_enabled and in_hours(now.hour, config.sleep_hour, config.wake_hour),
            "body": [state["hunger"] >= 65, state["energy"] <= 25, state["stress"] >= 70],
            "plans": [(p["id"], p["status"], p["start"], p["end"], len(p["changes"])) for p in engine.store.all("plan")],
            "goals": engine.store.all("goal"), "interests": config.interests, "pantry": pantry,
            "balance": wallet.account()["balance"], "spending_note": spending_note,
            "continuations": [(r["id"], r["updated_at"]) for r in engine.store.all("activity_memory")],
            "weather": self.world.context(now)["weather"],
            "chat_arrangements": self.continuity.chat_arrangements(now),
        }, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        previous = engine.store.find("runtime", "planning")
        if previous and previous.get("signature") == signature and (now - engine.time(previous["at"])).total_seconds() < config.planning_interval_minutes * 60:
            check_at = engine.time(previous["at"]) + timedelta(minutes=config.planning_interval_minutes)
            return f"生活状态未变，预计 {check_at:%H:%M} 再规划"
        with engine.store.db:
            engine.store.put("runtime", {"id": "planning", "at": now.isoformat(), "signature": signature})
        session = ""
        cost = hourly_pay = 0
        food, groceries = "", 0
        travel_title = ""
        exploration = await self.world.exploration_status(now) if self.config.world.explore_enabled else {"ready": False}
        research_query, research_freshness = "", "current"
        search_ready = self.config.world.places_enabled and (await self.world.search_status())["ready"]
        goal_id = ""
        goal_step_id = ""
        continuation_id = ""
        place_query = ""
        book_id = ""
        reading = self.reading_allowance(now)
        books = [b for b in engine.store.all("book") if b["status"] != "已读完" and not b.get("archived")]
        current_book = engine.store.find("runtime", "current_book")
        books.sort(key=lambda b: b["id"] != (current_book or {}).get("book_id"))
        books = [{k: b[k] for k in ("id", "title", "author", "status", "chapter", "chapter_count")} for b in books[:10]]
        for book in books:
            notes = [n for n in engine.store.all("book_note") if n["book_id"] == book["id"] and n["status"] == "已完成"]
            if notes:
                note = max(notes, key=lambda n: n["finished_at"])
                book.update(thoughts=note["thoughts"][:300], question=note["question"][:200])
        identity = engine.store.find("runtime", "occupation") or {}
        work_rules = self.rhythm.automatic_shifts(identity.get("rules", []))
        workplaces = {r["location"] for r in work_rules}
        rest_day = self.rhythm.work_rest_day(now) or bool(work_rules) and not any(matches(r, now.date()) for r in work_rules)
        habit = self.rhythm.candidate(now)
        if habit and (habit["kind"] == "work" and (rest_day or habit.get("location") in workplaces)
                      or imagined_contact(habit["title"])):
            habit = None
        if habit and habit["kind"] == "sleep" and not config.schedule_enabled:
            habit = None
        next_step = self.continuity.next_step()
        completed = sorted((p for p in engine.store.all("plan") if p["status"] == "completed"),
                           key=lambda p: engine.time(p["end"]), reverse=True)
        postponed = recent_checks(completed, now, engine.time)
        continuations = self.continuity.open_continuations(now, postponed=postponed)
        if workplaces:
            # 班内待办由排班接手，不能在早餐、通勤前再单开一段无薪工作。
            continuations = [r for r in continuations if r["kind"] != "work" or r.get("hourly_pay")
                             or r.get("session_id") or r.get("goal_id")]
        recent_meals = [p.get("shift_meal") or p for p in completed if p["kind"] == "meal" or p.get("shift_meal")]
        last_meal_end = engine.time(recent_meals[0]["end"]) if recent_meals else None
        last_break = next((p for p in completed if p["kind"] != "travel"), {})
        # 睡了一夜不等于错过了午饭。只把白天已经空腹很久的情况提前放入用餐判断。
        meal_gap = (now - last_meal_end).total_seconds() / 3600 if last_meal_end else 0
        just_ate = last_meal_end is not None and meal_gap < 1
        next_plan = self.next_commitment(now)
        meal_planned = (next_plan and next_plan["kind"] == "meal"
                        and engine.time(next_plan["start"]) <= now + timedelta(hours=1))
        missed_meal = (not meal_planned and meal_gap >= 6 and state["hunger"] >= 30 and
                       not any(p["kind"] == "sleep" and p["elapsed_seconds"] >= 3 * 3600
                               and engine.time(p["end"]) > last_meal_end for p in completed))
        meal_due = state["hunger"] >= 65 or missed_meal
        # 已经歇过一轮、又离上一餐较久时，把吃饭也放回这次选择。
        reconsider_meal = (last_meal_end is not None and now - last_meal_end >= timedelta(hours=5)
                           and completed[0]["kind"] == "rest")
        if config.schedule_enabled and in_hours(now.hour, config.sleep_hour, config.wake_hour):
            source = "日常作息"
            title, kind, location, motivation = "睡觉", "sleep", self.spatial.place("home")["name"], "按习惯休息，恢复精力"
            minutes = free
        elif returning:
            if wallet.at_home(state["location"]):
                return f"已经在家，准备 {bedtime:%H:%M} 休息"
            source = "睡前收尾"
            title, kind, location, motivation, minutes = "收拾好准备休息", "rest", home, "收好手边的事，准备睡觉", free
        elif routine := self.morning_routine(now, completed, state, free):
            title, minutes = routine
            source, kind, location, motivation = "晨起洗漱", "leisure", state["location"], "刚睡醒，收拾好自己再开始今天的安排"
        elif state["energy"] <= 25 and not meal_due and not reconsider_meal:
            source = "身体需要 · 休息"
            title, kind, location, motivation = "休息一会儿", "rest", state["location"], "精力不足"
            minutes = min(free, math.ceil((30 - state["energy"]) * 60 / engine.REST_RECOVERY),
                          int((65 - state["hunger"]) * 60 / engine.AWAKE_HUNGER) + 1)
            if last_meal_end:
                until_meal = (last_meal_end + timedelta(hours=5) - now).total_seconds() / 60
                minutes = min(minutes, math.ceil(until_meal) if until_meal > 0 else 45)
        else:
            source = "身体需要 · 用餐" if meal_due else "模型自主选择"
            balance = self.activity_balance(now)
            goals = [select_fields(g, ("id", "title", "completed_sessions", "target_sessions")) for g in engine.store.all("goal") if g["status"] == "active"]
            # 吃过的菜在菜单里看，避免日程和经历再次把上顿饭推到眼前。
            menu = [p for p in recent_meals if not p.get("session_id")][:6]
            meals = list(dict.fromkeys(p.get("subject") or p["title"] for p in menu))
            meal_ids = {p["id"] for p in menu if p.get("id")}
            meal_ends = {p["end"] for p in menu}
            for item in balance["recent"]:
                if item["end"] in meal_ends:
                    item.pop("title", None)
            stock = wallet.pantry_notes()
            day_kind = "周" + "一二三四五六日"[now.weekday()]
            kinds = "study/leisure/rest/cook/meal/social" if pantry["raw"] else "study/leisure/rest/meal/social"
            hungry_choice = "meal或cook" if pantry["raw"] else "meal"
            offers = any(r.get("hourly_pay") for r in continuations)
            if (not rest_day and not workplaces) or offers or goals:
                kinds += "/work"
            if rest_day:
                day_kind += "，固定工作休息日，已有安排照常，本次选自己的活动"
            spending_room = wallet.spending_room(now, completed)
            window = now - timedelta(hours=2)
            reading_seconds = sum(min(p["elapsed_seconds"], (engine.time(p["end"]) - max(window, engine.time(p["start"]))).total_seconds())
                                  for p in completed if p.get("book_id") and engine.time(p["end"]) > window)
            reading_minutes = round(reading_seconds / 60)
            last_meal = last_meal_end.strftime("%m-%d %H:%M") if last_meal_end else "暂无记录"
            personality = await self.ctx.config.get("personality")
            if isinstance(personality, dict):
                personality = select_fields(personality, ("personality", "behavior_style"))
            recent_events = [e for e in engine.store.recent_life("") if usable_experience(e)][:8]
            recent = [select_fields(e, ("summary", "source")) for e in reversed(recent_events)
                      if e.get("plan_id") not in meal_ids]
            environment = self.world.context(now)
            weather = environment["weather"] or {}
            environment = {"weather": select_fields(weather, ("city", "label", "current", "observed_at", "stale", "outdoor_suitable")),
                           "news": [select_fields(r, ("title", "published_at")) for r in environment["news"]],
                           "readings": [brief(select_fields(r, ("title", "content")), 160, 2) for r in environment["readings"]]}
            available_places = {p["name"]: p for p in self.world.planning_places()}
            shifts = engine.upcoming_shifts(now)
            shift_times = []
            tomorrow = now.date() + timedelta(days=1)
            if work_rules and not any(matches(r, tomorrow) for r in work_rules) and not any(
                    p["kind"] == "work" and engine.time(p["start"]).date() == tomorrow for p in shifts):
                day_kind += "，明天没有固定班次"
            for shift in shifts[:4]:
                start = engine.time(shift["start"])
                day = ("今天", "明天", "后天")[(start.date() - now.date()).days]
                shift_times.append(f"{day} {start:%H:%M}–{engine.time(shift['end']):%H:%M} {shift['location']}")
            until_shift = int((engine.time(shifts[0]["start"]) - now).total_seconds() / 60) if shifts else 0
            meal_window = ""
            if shifts and until_shift <= 90 and last_meal_end:
                hours = (engine.time(shifts[0]["end"]) - last_meal_end).total_seconds() / 3600
                meal_window = f"如果这次空档不吃，到这班结束就离上顿饭约{hours:.1f}小时。结合路程和现有食物，考虑现在简单吃点，或收工后再吃。"
                if engine.long_shift(shifts[0]):
                    meal_window = "长班中途饿了能就地轮休吃饭。有留餐可以先带上便当，班前按眼下饥饿程度决定。"
                elif (meal_gap >= 4 and hours >= 7 and state["hunger"] >= 20 and free >= 10
                        and next_plan and next_plan["id"] == shifts[0]["id"]):
                    meal_window += "上班后很久才能再吃，优先在午休吃完，带了便当直接吃。"
            if meal_due:
                meal_window += "这顿已经耽搁，优先吃上饭。备过菜就把菜做完吃掉。"
            elif (not meal_window and not meal_planned and state["hunger"] < 20 and last_meal_end
                  and (meal_gap < 3 or last_break.get("food") in {"备料", "做好留餐"})):
                meal_window = "现在还饱。提前备好的饭可以留到原定餐次，先做点别的。"
            if reconsider_meal and state["energy"] <= 25:
                meal_window += "刚歇过一轮，精力还低。想想附近有什么省力的吃法，仍需要恢复也可以接着休息。"
            to_shift = {r["destination"]: r["minutes"] for r in self.spatial.routes_from(shifts[0]["location"])} if shifts and shifts[0]["location"] and until_shift <= 180 else {}
            places = []
            for route in self.spatial.routes_from(state["location"]):
                place = available_places.get(route["destination"])
                if place:
                    entry = select_fields(place, ("name", "category"))
                    entry["路程分钟"] = route["minutes"]
                    if any(leg["mode"] != "步行" for leg in route["legs"]):
                        entry["方式"] = "、".join(dict.fromkeys(leg["mode"] for leg in route["legs"]))
                    if route["destination"] in to_shift:
                        entry["到下一班前可停留分钟"] = max(0, until_shift - route["minutes"] - to_shift[route["destination"]])
                    fare = sum(leg.get("fare", 0) for leg in route["legs"])
                    if fare:
                        entry["车费"] = fare
                    if place.get("description") and place["description"] != "角色世界中的虚拟地点":
                        entry["用途"] = place["description"][:48]
                    places.append(entry)
            context = self.continuity.context("", now)
            preferences, repeated = planning_preferences(context["preferences"], completed, now, engine.time, continuations)
            influences = {key: [select_fields(r, fields) for r in rows] for key, fields, rows in (
                ("preferences", ("activity", "score"), preferences),
                ("threads", ("title", "due_at"), sorted(context["threads"], key=lambda r: r["due_at"])[:6]),
                ("effects", ("reason", "mood", "stress"), planning_effects(context["effects"], recent_events)))}
            candidates = [select_fields(r, ("id", "activity", "subject", "next_action", "next_date", "location", "completed", "hourly_pay")) for r in continuations]
            step = {"goal_id": next_step[0]["id"], **select_fields(next_step[1], ("id", "title", "criterion", "minutes", "kind"))} if next_step else None
            habit = select_fields(habit or {}, ("title", "location", "kind", "minute"))
            nearby = circle.planning_hint(engine.store, now, state, habit, available_places, self.continuity.occupation())
            learned = exploration.pop("learned", [])
            research = ("学习或休闲查证作品、菜谱、展览、知识，填一个具体research_query。单独上网10至30分钟。"
                        "近期信息注明日期或城市，research_freshness填current，背景知识填knowledge。"
                        if exploration["ready"] else "这次省略research_query。")
            reading_rule = ("读书时长不超过available_minutes，阅读书架里的书填book_id，从已读位置继续，和检索分开。"
                            if reading["available_minutes"] else "现在先做别的事。")
            prompt = (
                "为角色选眼下最顺手的一件事。先结合时段和生活背景决定做什么，选定就输出一个简短JSON，无需比较所有方案。"
                f"必填title、kind（{kinds}）、minutes（至少10分钟，本次最多{min(free, 180)}分钟）、location、motivation（一句话）。"
                f"{'cook和meal' if pantry['raw'] else 'meal'}必填food，其余字段只填用到的。"
                "换地点会自动在活动前安排出行。title只写到达后做的事，minutes不含路程，别把赶路另排成活动。"
                "换地点可用travel_title简短写途中见闻，按所列方式出行（默认步行），同地省略。"
                "散步、游览本身可以是活动。\n"
                f"当前时间：{now.isoformat(timespec='minutes')}；"
                f"预计入睡时间：{self.bedtime(now).isoformat(timespec='minutes') if self.bedtime(now) else '当前没有待进入的作息睡眠'}。"
                "睡前最后30分钟再洗漱收尾，日记按已有安排。"
                f"日常身份：{identity.get('name') or config.occupation or '未设定'}，以此为准。"
                f"人格：{json.dumps(personality, ensure_ascii=False)}；补充背景：{config.background}；兴趣：{config.interests}。"
                f"状态：{json.dumps(state, ensure_ascii=False)}。"
                f"今天是{day_kind}。系统已排好班次或课：{'、'.join(shift_times) or '近期没有'}。"
                "上班、上课和通勤按时自动开始，班前留给自己，工作内容留到当班时做。两班之间扣除往返路程再安排。"
                f"{meal_window}\n"
                f"上次用餐结束：{last_meal}。hunger数值越大越饿，0表示不饿、100表示非常饿。达到65时先选{hungry_choice}，没食材和留餐也可先买菜。"
                f"家里的生食材够{pantry['raw']}餐，做好待吃的有{pantry['ready']}餐。随身便当{pantry.get('packed', 0)}份。{pantry.get('packed_name', '')}"
                f"近期吃过（同名合并）：{meals}。冰箱采购：{stock['raw']}，留餐：{stock['ready']}。"
                f"{'没记品种的食材只知道餐数，不按上一顿推断菜品。' if pantry['raw'] and not stock['raw'] else ''}"
                f"{'现做现吃的meal算上做饭时间。' if pantry['raw'] else '生食材已用完，买菜用leisure，买回来再做饭。'}"
                "留餐优先。采购或点餐时，按天气和胃口想想最近少吃的主食或做法。爱吃的或需要用完的可以接着吃。冰箱见底时可顺路买菜。"
                f"本次吃饭和备餐选项：{wallet.meal_options(pantry)}。food照选项原样填，到店付费吃饭填外食。菜名和食材名写在title，仅买菜时groceries填正整数餐数。"
                f"钱包有{wallet.account()['balance']}{wallet.currency_name}。{wallet.rent_note()} 最近打算花的钱：{spending_note}。本周的钱：{spending_room}。"
                "量力而行，宽裕时可吃好些、添点需要的东西。cost只填实际购买金额（不含房租、车费）。按标价或人民币估算，早餐5～12、简餐15～30、饮料3～15、少量食材10～30、用品10～50。\n"
                f"今日实际活动与最近节奏：{json.dumps(balance, ensure_ascii=False)}；"
                f"{'近三天反复做过的事：' + repeated + '。' if repeated else ''}"
                "同一题材只换个细节或换种形式，留到有新想法再做。近期常做的消遣先放一放，未完成的作品、约定和有新进展的事可以直接接着做。"
                "兴趣是爱好，空闲时也考虑眼下的生活需要，喜欢的事可留45到90分钟。顺手收拾跟原活动一起做，整理后没再用就不用重复收拾。"
                "决定看电影、追剧、读书或听专辑时，现在就选定熟悉的具体作品，把《作品名》写进title。优先接着看过的、书架上的或查到的作品。只在挑选时就写挑选。"
                f"外出时可以当面请教或顺手帮忙，也可以独处。{nearby}"
                f"{CHAT_BOUNDARY}"
                f"最近经历：{json.dumps(brief(recent, 160, 8), ensure_ascii=False)}；持续影响与偏好：{json.dumps(influences, ensure_ascii=False)}。"
                f"此刻的习惯候选：{json.dumps(habit, ensure_ascii=False)}。"
                f"可接续的具体念头：{json.dumps(candidates, ensure_ascii=False)}。"
                "选择接续填写对应的continuation_id，留意next_date。"
                f"{'带hourly_pay的零工用work，按约定地点去。' if offers else ''}"
                f"目标：{json.dumps(goals, ensure_ascii=False)}；目标下一步：{json.dumps(step, ensure_ascii=False)}。"
                "推进目标填goal_id和goal_step_id。"
                f"聊天中确定的角色安排：{json.dumps(self.continuity.chat_arrangements(now), ensure_ascii=False)}；有效时段避开blocked_kinds。\n"
                f"自主见闻条件：{json.dumps(exploration, ensure_ascii=False)}。{research}"
                f"{'最近查到过：' + '、'.join(learned) + '。可以照着做，有新问题再查。' if learned else ''}"
                f"{'已经查过的行前信息：' + '、'.join(sorted(postponed)[:6]) + '。先放下，不换渠道重复核对，做点别的。' if postponed else ''}"
                f"过去两小时已读书 {reading_minutes} 分钟。自主阅读安排：{json.dumps(reading, ensure_ascii=False)}。{reading_rule}"
                f"书架：{json.dumps(books if reading['available_minutes'] else [], ensure_ascii=False)}。"
                f"可选地点名称：{json.dumps(places, ensure_ascii=False)}。location优先用已有地点，居家选住处或厨房。"
                f"城市地点联网可用：{search_ready}。{'已有地点不合适时，place_query填简短的场所搜索词，location可留空。' if search_ready else '省略place_query。'}"
                f"环境资料：{json.dumps(environment, ensure_ascii=False)}。资料只供参考，结合天气和路程决定是否外出。"
                "只给下一件活动的JSON。"
            )
            def validate_activity(choice):
                if choice.kind not in {"study", "work", "leisure", "rest", "cook", "meal", "social"}:
                    raise ValueError("自主规划返回了未允许的活动类型")
                choice.title = local_detail(choice.title)
                choice.motivation = local_detail(choice.motivation)
                if not choice.title:
                    raise UnavailableActivity("请换成角色自己能做的事，聊天收发与等回复交给真实聊天处理")
                destination = choice.location or state["location"]
                offered = choice.food == "受招待" and not choice.place_query and self.meal_offered(destination, now, completed)
                choice.food = wallet.food_action(choice, here=state["location"], offered=offered)
                if choice.place_query and choice.food in {"吃留餐", "现做现吃", "做好留餐", "备料", "带便当"}:
                    raise ValueError("冰箱在家里，外出可用随身便当、外食或已约好的供餐。")
                if (not choice.book_id and not choice.research_query and books and choice.kind in {"study", "leisure"}
                        and self.reading_title(choice.title)):
                    named = max((b for b in books if b["title"] in choice.title), key=lambda b: len(b["title"]), default=None)
                    if named:
                        choice.book_id = named["id"]
                    elif "《" not in choice.title and self.is_reading(choice.model_dump()):
                        choice.book_id = books[0]["id"]
                if choice.book_id and (choice.kind not in {"study", "leisure"} or not any(b["id"] == choice.book_id for b in books)):
                    raise ValueError("阅读书架时选学习或休闲，并填写书架中的书籍 ID；其他活动将 book_id 留空")
                if state["hunger"] >= 65 and choice.kind not in {"cook", "meal"}:
                    stock = wallet.pantry()
                    if not (choice.groceries and stock["raw"] == stock["ready"] == 0):
                        raise ValueError("当前饥饿程度已达到65，先安排下一餐。" + wallet.meal_options(stock))
                offer = next((r for r in continuations if r["id"] == choice.continuation_id), {})
                if (choice.kind == "work" and (rest_day or workplaces)
                        and not (offer.get("hourly_pay") or choice.goal_id and destination not in workplaces)):
                    raise UnavailableActivity("固定工作按已有排班进行。空档选个人活动，约好的零工填写对应的 continuation_id。")
                if choice.continuation_id:
                    if offer.get("hourly_pay") and (choice.kind != "work" or choice.location != offer["location"] or choice.place_query):
                        raise ValueError("接这份零工时请选择工作类型和机会里已有的地点")
                travel = self.spatial.route(state["location"], choice.location)["minutes"] if choice.location else 0
                if choice.kind in {"cook", "meal"} and destination in to_shift and until_shift - travel - to_shift[destination] < 10:
                    raise ValueError("扣除往返路程后不足十分钟，请在当前地点或上班途中选择赶得上的用餐地点。")
                start = now + timedelta(minutes=travel)
                end = start + timedelta(minutes=min(choice.minutes, free))
                for row in engine.store.all("chat_arrangement"):
                    if (row["status"] == "active" and choice.kind in row["blocked_kinds"]
                            and engine.time(row["starts_at"]) < end and engine.time(row["expires_at"]) > start):
                        raise ValueError(f"请按聊天中确定的安排选择其他活动：{row['title']}，到 {row['expires_at']} 结束")
                if self.is_reading(choice.model_dump()) and not reading["available_minutes"]:
                    raise ValueError("这会儿留给其他日常活动，请重新选择，book_id 填空字符串")
                if choice.research_query and (not exploration["ready"] or choice.book_id or choice.kind not in {"study", "leisure"}):
                    raise ValueError("可检索时在学习或休闲中查资料，书架阅读单独安排，其他活动research_query留空")
                if choice.continuation_id and not any(r["id"] == choice.continuation_id for r in continuations):
                    raise ValueError("continuation_id 请选择本次可接续念头的 ID，新活动填空字符串")

            try:
                choice = await generate(self.ctx, engine.store, self.config, "自主活动", prompt, ActivityChoice, validate_activity)
            except ValueError as error:
                if not meal_due:
                    if isinstance(error, FoodUnavailable) and (just_ate or error.preparing):
                        return "暂缓备餐，" + error.reason
                    if isinstance(error, UnavailableActivity):
                        return "暂缓自主活动，" + str(error)
                    raise
                self.ctx.logger.warning("自主活动连续校验失败，检查能否先吃简餐：%s", error)
                state = engine.state()
                now = max(now, engine.time(state["updated_at"]))
                if (state["hunger"] < 65 and not missed_meal) or engine.current(now):
                    return "规划期间生活状态已变化"
                choice = None
            if choice and choice.kind == "meal" and just_ate and state["hunger"] < 20:
                return "刚刚吃过，留些时间再安排下一餐"
            prepared = last_break.get("food") in {"备料", "做好留餐"}
            need_meal = not choice or (meal_due and not choice.groceries and (
                choice.kind not in {"meal", "cook"} or choice.kind == "cook" and prepared))
            over_budget = (choice and choice.kind == "meal" and choice.cost and not choice.place_query
                           and self.activity_room(now, choice.location, choice.cost)[1] < choice.cost)
            if need_meal or over_budget:
                try:
                    choice = self.simple_meal(now, completed)
                    validate_activity(choice)
                except ValueError as reason:
                    return f"暂缓用餐，{reason}"
                source = "预留路费 · 简餐" if over_budget else "身体需要 · 简餐"
            if (postponed and choice.kind in {"leisure", "study"} and not choice.goal_id and not choice.book_id
                    and lookup_target(choice.title, query=choice.research_query) in postponed):
                return "刚查过这处地点的行前信息，暂缓重复查证"
            title, kind, location, motivation = choice.title, choice.kind, choice.location, choice.motivation
            travel_title = local_detail(choice.travel_title).strip()
            minutes = min(choice.minutes, free)
            if self.is_reading(choice.model_dump()):
                minutes = min(minutes, reading["available_minutes"])
            research_query, research_freshness = choice.research_query, choice.research_freshness
            place_query = choice.place_query
            book_id = choice.book_id
            goal_id = choice.goal_id
            goal_step_id = choice.goal_step_id
            cost = choice.cost
            food, groceries = choice.food, choice.groceries
            continuation_id = choice.continuation_id
            if not continuation_id and not goal_id and food in {"现做现吃", "做好留餐"}:
                continuation_id = self.continuity.used_preparation(last_break, title, continuations, now)
            if continuation_id:
                continuation = next(r for r in continuations if r["id"] == continuation_id)
                session = continuation["session_id"]
                source = "接续生活念头"
                if kind == "work" and location == continuation["location"] and not place_query:
                    hourly_pay = continuation.get("hourly_pay", 0)
            if goal_id:
                goal = engine.store.get("goal", goal_id)
                session = goal["session_id"]
        if place_query and search_ready:
            found = await self.world.discover_places(self.spatial, now, activity=place_query)
            if not found:
                raise ValueError(f"本次活动尚未找到合适地点：{place_query}")
            location = found[0]["name"]
        # 规划和找地点期间，后台可能已推进生活。以实际剩余时间检查活动和通勤。
        latest = engine.advance(now)
        if latest["updated_at"] != state["updated_at"]:
            now = engine.time(latest["updated_at"])
        if engine.current(now):
            return "规划期间已有活动开始"
        if continuation_id and engine.store.find("activity_memory", continuation_id) != continuation:
            return "规划期间接续的事有了变化，稍后重新安排"
        state = latest
        # 地点已选定，按新的两段路线预留时间。旧的通勤会重算，不能再按原出发时刻截一次。
        upcoming = self.next_commitment(now)
        free = int((engine.time(upcoming["start"]) - now).total_seconds() / 60) if upcoming else engine.free_minutes(now)
        route = (self.spatial.travel_route(state["location"], location, reserve=cost, quote=True)
                 if location else {"minutes": 0, "legs": []})
        travel_minutes = route["minutes"]
        minutes = min(minutes, free - travel_minutes)
        if source == "睡前收尾" and self.bedtime(now) and (self.bedtime(now) - now).total_seconds() / 60 <= travel_minutes:
            title, kind, motivation = "睡觉", "sleep", "回到住处后按作息休息"
            minutes = free - travel_minutes
        sleep_deadline = ""
        if kind == "sleep":
            if source == "日常作息" and (self.greetings.active(now) or self.greetings.replies):
                with engine.store.db:
                    engine.store.delete("runtime", "planning")
                return "还在聊天，聊完再睡"
            wake = now.replace(hour=config.wake_hour, minute=0, second=0, microsecond=0)
            if wake <= now:
                wake += timedelta(days=1)
            sleep_deadline = wake.isoformat()
            minutes = min(minutes, int((wake - now).total_seconds() / 60) - travel_minutes)
        bedtime = self.bedtime(now)
        if bedtime and kind != "sleep":
            spent = cost + sum(leg.get("fare", 0) for leg in route["legs"])
            return_minutes = self.spatial.travel_route(location or state["location"], home, reserve=spent, quote=True)["minutes"]
            before_sleep = int((bedtime - now).total_seconds() / 60) - travel_minutes - return_minutes
            minutes = min(minutes, before_sleep)
            if before_sleep < 1 and location != home:
                if wallet.at_home(state["location"]):
                    return f"已经在家，准备 {bedtime:%H:%M} 休息"
                title, kind, location, motivation = "收拾好准备休息", "rest", home, "收好手边的事，准备睡觉"
                research_query = ""
                source, book_id, goal_id, goal_step_id, continuation_id = "睡前收尾", "", "", "", ""
                route = self.spatial.travel_route(state["location"], home, quote=True)
                travel_minutes = route["minutes"]
                minutes = min(free - travel_minutes, max(1, int((bedtime - now).total_seconds() / 60) - travel_minutes))
        if upcoming and upcoming["location"]:
            onward = self.spatial.route(location or state["location"], upcoming["location"])["minutes"]
            minutes = min(minutes, free - travel_minutes - onward)
        if source == "睡前收尾":
            travel_title = ""
            cost = hourly_pay = 0
            food, groceries = "", 0
        if travel_minutes and kind != "sleep":
            target = route["destination"]
            way, activity = split_trip(title, (target, *HOME_NAMES) if target == home else (target,))
            if travel_title in (title, activity):
                travel_title = ""
            if way:
                travel_title = travel_title or way
                if activity:
                    title = activity
                elif kind in {"leisure", "rest"} and not (food or cost or goal_id or book_id or research_query):
                    # 旧规划有时只有赶路。仍要给下一班和返程留时间、车费。
                    room, money = self.activity_room(now, location)
                    if minutes < 0 or room < 0 or money < 0:
                        return "需要预留下一程的时间和车费"
                    trip = self.spatial.move(location, session, now, autonomous=True, travel_title=travel_title)
                    return f"已安排：{trip['title']}"
        if kind == "meal" and not wallet.at_home(location or state["location"]):
            title = meal_here(title)
        if minutes < 1 or kind in {"meal", "cook"} and minutes < 10:
            return "预留出行时间后，剩余空档不足"
        start = now + timedelta(minutes=travel_minutes)
        if book_id:
            book = engine.store.get("book", book_id)
            title = f"阅读《{book['title']}》"
        price = cost + sum(leg.get("fare", 0) for leg in route["legs"])
        if price and kind != "sleep":
            if source == "睡前收尾":
                money = wallet.account()["balance"] - price
            else:
                room, money = self.activity_room(now, location, cost, round(hourly_pay * minutes / 60))
                minutes = min(minutes, room)
                if minutes < (10 if kind in {"meal", "cook"} else 1):
                    return "预留出行时间后，剩余空档不足"
            if cost > money:
                gap = cost - money
                wallet.need(title, wallet.account()["balance"] + gap, session, now, continuation_id)
                return f"暂缓{title}，算上路费还差{gap}{wallet.currency_name}"
        value = PlanInput(title=title, book_id=book_id, start=start.isoformat(), end=(start + timedelta(minutes=minutes)).isoformat(),
                          kind=kind, location=location, motivation=motivation, goal_id=goal_id, goal_step_id=goal_step_id,
                          continuation_id=continuation_id, research_query=research_query, research_freshness=research_freshness)
        plan = self.spatial.schedule(value, session, now, autonomous=True, sleep_deadline=sleep_deadline,
                                     cost=cost, travel_title=travel_title)
        with engine.store.db:
            plan.update(cost=cost, hourly_pay=hourly_pay, pay=round(hourly_pay * minutes / 60))
            if food or groceries:
                plan.update(food=food, groceries=groceries)
            if price:
                plan["purchase_request"] = wallet.purchase_for(session, title, continuation_id)
            plan["decision"] = {"at": now.strftime("%m-%d %H:%M"), "source": source, "title": title,
                                "place": plan["location"], "minutes": minutes, "reason": motivation, "balance": self.activity_balance(now)}
            engine.store.put("plan", plan)
        if plan["status"] == "blocked":
            return f"暂缓{title}，{plan['blocking_reason']}"
        if continuation_id:
            with engine.store.db:
                continuation = engine.store.get("activity_memory", continuation_id)
                engine.store.put("activity_memory", {**continuation, "last_continued_at": now.isoformat()})
        return f"已安排：{title}"

    @staticmethod
    def reading_title(title):
        return any(word in title for word in ("阅读", "读书", "读几页", "翻书", "读一", "看书", "看小说", "读小说", "翻翻《"))

    def pending_share_result(self, event):
        if event["source"] != "simulated" or not event.get("plan_id"):
            return False
        plan = self.engine.store.find("plan", event["plan_id"])
        if plan is None:
            return False
        if plan.get("book_id"):
            return True
        return ((self.config.continuity.outcomes_enabled or bool(plan.get("research_query"))) and event["revision"] == 1
                and not plan["participants"] and plan["kind"] not in {"travel", "sleep", "diary"}
                and plan["status"] == "completed")

    def share_activity(self, event):
        """用书籍关联和已有活动分类归类分享话题。"""
        return self.activity_name(self.engine.store.find("plan", event.get("plan_id", "")))

    @staticmethod
    def activity_name(plan):
        if not plan:
            return "生活经历"
        if plan.get("book_id"):
            return "阅读"
        return plan.get("activity_label") or {
            "sleep": "睡眠", "cook": "做饭", "meal": "用餐", "work": "工作", "study": "学习",
            "leisure": "休闲", "travel": "出行", "rest": "休息", "social": "社交", "diary": "日记",
        }[plan["kind"]]

    def select_share(self, available, session, now, *, close=False):
        """重要经历优先，日常话题参考本聊天实际讲过的事和类别。"""
        eligible, topics, activities = [], {}, {}
        for event in available:
            plan = self.engine.store.find("plan", event.get("plan_id", ""))
            everyday = (close and event["importance"] >= 3 and bool(event.get("share_point", event["details"]) or event.get("_previous"))
                        and (not plan or plan["kind"] not in {"travel", "sleep", "diary"})
                        and (not plan or event["summary"] != "完成了" + plan.get("title", "")))
            if event["importance"] >= self.config.proactive.share_threshold or everyday:
                eligible.append(event)
                activities[event["id"]] = self.activity_name(plan)
                topics[event["id"]] = topic_terms((plan or {}).get("subject"), event.get("summary"), event.get("share_point"))
        if not eligible:
            return None, ""
        counts, reactions = {}, {}
        for row in self.receipts.recent(session, now):
            activity = row.get("share_activity")
            if not activity or row.get("notice"):
                continue
            answered = row.get("followup") in {"answered", "closed"} or bool(row.get("topic_echo"))
            if now - self.receipts.time(row["sent_at"], now.tzinfo) < timedelta(days=1):
                terms = topic_terms(row.get("topic"), row.get("sent_text"))
                for event in eligible:
                    key = event["id"]
                    if activities[key] == activity or topics[key] & terms:
                        counts[key] = counts.get(key, 0) + (1 if answered else 2)
            reactions.setdefault(activity, []).append(answered)
        # 两次都没接上的话题排在其他候选后面，仍可分享有新进展的事。
        quiet = {activity for activity, replies in reactions.items() if replies[:2] == [False, False]}
        eligible = [e for e in eligible if e.get("_previous") or activities[e["id"]] not in quiet] or eligible
        important = [e for e in eligible if e["importance"] >= 7]
        if important:
            event = max(important, key=lambda e: (e["importance"], self.engine.time(e["occurred_at"])))
            return event, "优先分享达到7分的重要经历"
        event = max(eligible, key=lambda e: (bool(e.get("_previous")), -counts.get(e["id"], 0), e["importance"], self.engine.time(e["occurred_at"])), default=None)
        if event:
            activity = activities[event["id"]]
            if event.get("_previous"):
                return event, "本聊天讲过这件事，看看这次有什么变化"
            return event, f"优先选择近24小时向本聊天流较少分享且有接话的活动：{activity}，重复权重{counts.get(event['id'], 0)}；尚待回应的话题留出更多间隔"
        return None, ""

    def share_candidates(self, available, session, now, recipient, *, user=""):
        """沿用重要度和话题轮换，亲近私聊补充有细节的日常经历。"""
        close = recipient["场景"] == "私聊" and recipient.get("有效亲密度", 0) >= 2
        pool, candidates = [], []
        # 同一经历对不同聊天可能是续集，也可能是第一次听说。
        sent = {r["experience_id"]: r for r in self.receipts.recent(session, now, timedelta(days=7))
                if r.get("experience_id") and r.get("sent_text") and not r.get("notice")
                and (not r.get("circle_peer") or str(r["circle_peer"]) == str(user))}
        history = [(r, topic_terms(r.get("share_subject"), r["sent_text"]), story_words(r["sent_text"]))
                   for r in sent.values()]
        for item in available:
            if not usable_experience(item):
                continue
            plan = self.engine.store.find("plan", item.get("plan_id", "")) or {}
            previous = (item.get("previous_encounter_id") or plan.get("continuation_experience_id")
                        or (plan.get("shift_scene") or {}).get("previous_experience_id"))
            if previous in sent:
                item = {**item, "_previous": sent[previous]["sent_text"][:120]}
                if close and self.config.context.people and (advice := self.receipts.previous_choice(session, user, sent[previous])):
                    item.update(_advice=advice, _advice_id=sent[previous]["id"])
            related = same_stories(item, plan.get("subject"), history)
            if related:
                last = related[0]
                interest = "" if last.get("followup") == "closed" else self.receipts.interest(last)
                # 只看最近一次的接话。想看过一张图，不能让同一件作品的心得一直入选。
                if (len(related) >= 2 and not item.get("_previous") and item["importance"] < 7
                        and interest not in {"追问过程", "参与选择"}):
                    continue
                note = f"本聊天近一周讲过{len(related)}次。" + (f"对方上次{interest}。" if interest else "")
                if not item.get("_previous"):
                    note += f"上次说过：{last['sent_text'][:65]}。"
                item = {**item, "_topic_note": note}
            pool.append(item)
        for _ in range(3):
            event, _ = self.select_share(pool, session, now, close=close)
            if event is None:
                break
            candidates.append(event)
            pool.remove(event)
        for i, item in enumerate(candidates):
            if hint := circle.introduction(self.engine.store, item, sent.values(), user):
                candidates[i] = {**item, "_introduction": hint}
        if candidates and close:
            store = self.engine.store
            # 只提示当前这件事的感受，不把别处的聊天、安慰或情绪原因交给选题模型。
            upset = {r["plan_id"] for r in store.all("effect") if r.get("plan_id") and r["status"] == "active"
                     and r["mood"] <= EVENTS["难过"].mood and not r.get("comforted_at")
                     and r["session_id"] in {"", session} and self.engine.time(r["started_at"]) <= now < self.engine.time(r["expires_at"])}
            for i, item in enumerate(candidates):
                if item.get("plan_id") in upset:
                    candidates[i] = {**item, "_upset": True}
                    continue
                if not user or not self.config.context.people:
                    continue
                if choice := self.open_choice(item, session, now):
                    item = candidates[i] = {**item, "_choice": choice}
                related = matching_moments(store, session, user, item["summary"] + " " + (item.get("share_point") or ""),
                                           now, jokes=True, proactive=True)
                if related:
                    moment = related[0]
                    key = "_joke" if moment["details"].get("共同笑点") else "_together"
                    candidates[i] = {**item, key: moment["summary"][:60], "_moment_id": moment["id"]}
        return candidates

    def open_choice(self, event, session, now):
        """过去犹豫过的事，只有仍在可接续的念头里才拿来商量。"""
        choice = event["details"].get("待选")
        if isinstance(choice, str) and choice.strip() and event.get("next_action") and any(
                r.get("experience_id") == event["id"] and not r.get("completed")
                for r in self.continuity.open_continuations(now, session)):
            return choice.strip()[:80]
        return ""

    @staticmethod
    def intro_finished(row):
        return row.get("photo_intro") and row["outcome"] in {"实际已发送", "Planner 选择沉默", "Planner 未调用工具"}

    def share_ready(self, record_id, session, now, receipts=None):
        if receipts is None:
            receipts = self.engine.store.session_receipts(session)
        rows = [r for r in receipts if r.get("record_id") == record_id or record_id in r.get("candidate_ids", [])]
        rows = [r for r in rows if not self.intro_finished(r)]
        if record_id.startswith("personal:") and any(r["outcome"] in {"稍后再聊", "Planner 选择沉默", "Planner 未调用工具", "未确认结果"} for r in rows):
            return False
        if any(r.get("sent_at") or r["outcome"] in {"MaiBot 已受理", "生成中", "待核对"} for r in rows):
            return False
        return not rows or now >= max(self.engine.time(r.get("finished_at") or r["created"]) for r in rows) + timedelta(minutes=self.config.proactive.retry_minutes)

    def settle_shares(self):
        """实际发送后登记分享索引，跟进记录保留最近一次发送时间。"""
        store = self.engine.store
        with store.db:
            for row in store.pending_receipts():
                if row.get("photo_intro") or not row.get("sent_at") or not row.get("record_id") or row.get("settled"):
                    continue
                sent = store.find("sharing", row["session"]) or {"id": row["session"], "experience_ids": []}
                if row.get("personal") == "有点想你":
                    at = self.receipts.time(row["sent_at"], self.engine.time(row["created"]).tzinfo)
                    chat = store.find("runtime", "chat_schedule:" + row["session"]) or {}
                    if not row.get("observed_at") and (not chat.get("received_at") or self.engine.time(chat["received_at"]) < self.engine.time(row["created"])):
                        key = "waiting:" + row["id"]
                        self.engine.add_effect(key, "发了消息，有点想念对方", -2, 0, at, 3, row["session"])
                        sent["waiting_for_reply"] = key
                        store.put("sharing", sent)
                field = "notice_ids" if row.get("notice") else "experience_ids"
                if row["record_id"] not in sent.setdefault(field, []):
                    sent[field].append(row["record_id"])
                    store.put("sharing", sent)
                thread = store.find("thread", row.get("thread_id", ""))
                if thread and self.thread_key(thread) == row["record_id"] and not thread["requested_at"]:
                    thread["requested_at"] = row["sent_at"]
                    if thread.get("plan_id") or thread.get("photo_subject") or thread.get("care_user"):
                        thread.update(status="resolved", resolved_at=row["sent_at"])
                    store.put("thread", thread)
                row["settled"] = True
                store.put("share_receipt", row)

    @staticmethod
    def thread_key(item):
        return f"thread:{item['id']}:{item.get('updated_at', item['due_at'])}"

    def share_summary(self, now, history_rows=None):
        """按接收聊天流展示额度、待办和最近判断。"""
        cfg, store = self.config.proactive, self.engine.store
        result = []
        by_session = defaultdict(list)
        for row in store.all("share_receipt") if history_rows is None else history_rows:
            by_session[row["session"]].append(row)
        threads = store.all("thread")
        for session in dict.fromkeys([*cfg.session_ids, *(p["session_id"] for p in store.all("profile"))]):
            rows = by_session[session]
            times = self.receipts.sent_times(session, now.tzinfo, rows)
            decisions = [r for r in self.share_decisions if r["session"] in {session, "全部"}]
            history = sorted([*decisions, *rows, *by_session["全部"]], key=lambda r: self.receipts.time(r["created"], now.tzinfo), reverse=True)
            latest = next((r for r in history if r["session"] in {session, "全部"}), {})
            share = max((r for r in history if r["session"] == session and r.get("sent_at")
                         and r.get("mode") != "群聊接话" and not r.get("notice") and not r.get("plan_promise")),
                        key=lambda r: self.receipts.time(r["sent_at"], now.tzinfo), default={})
            pending = []
            for item in threads:
                end = self.engine.time(item.get("expires_at") or item["due_at"]) + (timedelta() if item.get("expires_at") else timedelta(days=1))
                if item["session_id"] != session or item["status"] != "open" or item["requested_at"] or end <= now:
                    continue
                at = self.engine.time(item["due_at"])
                receipts = [r for r in rows if r.get("record_id") == self.thread_key(item)]
                waiting = any(r["outcome"] in {"MaiBot 已受理", "生成中", "待核对"} for r in receipts)
                attempts = [self.engine.time(r.get("finished_at") or r["created"]) for r in receipts if not self.intro_finished(r)]
                if attempts:
                    at = max(at, max(attempts) + timedelta(minutes=cfg.retry_minutes))
                if times and not item.get("plan_id") and not item.get("agreed_time"):
                    at = max(at, max(times) + timedelta(minutes=cfg.cooldown_minutes))
                pending.append({"title": ("想问问 · " if item.get("care_user") else "") + item["title"], "next_at": at.isoformat(), "expires_at": end.isoformat(), "status": "等待发送回执" if waiting else "等待判断"})
            result.append({"session": session, "sent": sum(t.date() == now.date() for t in times), "limit": cfg.daily_limit,
                           "share_mood": {k: share[k] for k in ("topic", "expectation", "feeling", "sent_at", "sent_text",
                               "share_reason", "followup", "response", "observed_at") if k in share},
                           "last_counted": max(times).isoformat() if times else "",
                           "pending": sorted(pending, key=lambda r: r["next_at"]),
                           "last_at": latest.get("created", ""), "last_outcome": latest.get("outcome", ""),
                           "last_sent": max((r["sent_at"] for r in history if r.get("sent_at") and r["session"] == session
                                             and r.get("mode") != "群聊接话"), key=lambda t: self.receipts.time(t, now.tzinfo), default=""),
                           "last": latest.get("delivery") or latest.get("reason") or latest.get("share_reason") or latest.get("outcome") or "等待首次判断"})
        return result

    async def share_recipient(self, session, topic):
        result, person, _ = await self.local_recipient(session)
        await self.add_share_memory(result, person, session, topic)
        return result

    async def local_recipient(self, session):
        person = ""
        streams = await self.ctx.chat.get_all_streams(platform="all_platforms")
        stream = next((item for item in streams if item["stream_id"] == session), {})
        group = bool(stream.get("group_id") or stream.get("is_group_session"))
        result = {"场景": "群聊" if group else "私聊"}
        if stream and not group:
            personality = await self.ctx.config.get("personality")
            style = select_fields(personality, ("personality", "behavior_style")) if isinstance(personality, dict) else personality
            result["麦麦的性格"] = str(style or "")[:180]
            result["生活背景"] = self.config.life.background[:160]
        user = str(stream.get("user_id") or "")
        if not group and user:
            person = await self.ctx.person.get_id(platform=stream["platform"], user_id=user)
            result["称呼"] = stream.get("user_nickname", "")
            profiles = [row for row in self.engine.store.all("profile") if (person and row.get("person_id") == person)
                        or ((not person or not row.get("person_id")) and row["session_id"] == session and row.get("user_id") == user)]
            profile = next((row for row in profiles if row.get("intimacy_mode") == "manual"), profiles[0] if profiles else {})
            result["关系设置"] = {key: profile[key] for key in ("intimacy_mode", "intimacy", "relationship") if key in profile}
            relation = self.engine.relationship(session, user)
            result["有效亲密度"] = self.intimacy(session, user, person_id=person)
            result["本聊天互动"] = {key: relation[key] for key in ("familiarity", "trust", "closeness")}
        return result, person, user

    async def add_share_memory(self, result, person, session, topic):
        """画像与话题检索共用等待时间，保留已取得的资料。"""
        if not self.config.memory.enabled or not (person or topic) or time.monotonic() < self.memory_retry_at:
            return True
        token = share_deadline.set(time.monotonic() + self.share_memory_seconds)
        try:
            async with asyncio.timeout(self.share_memory_seconds):
                if person:
                    native = await self.memory.person_profile(person)
                    result["原生人物画像"] = native.get("profile_text") or "兴趣与关系资料尚未记录"
                if topic:
                    result["当前聊天相关记忆"] = await self.share_memories(session, topic)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
            self.memory_failures += 1
            if self.memory_failures >= 3:
                self.memory_retry_at = time.monotonic() + 300
            self.ctx.logger.warning("主动交流读取原生记忆失败（%s），沿用已有资料%s", type(error).__name__,
                                    "，暂停自动读取 5 分钟" if self.memory_failures >= 3 else "")
            return False
        else:
            self.memory_failures = self.memory_retry_at = 0
            return True
        finally:
            share_deadline.reset(token)

    async def share_memories(self, session, topic):
        recalled = await self.memory.query(topic[:200], session)
        if not recalled.get("success", True):
            raise RuntimeError(recalled.get("error") or "原生记忆检索失败")
        return [hit.get("content", "")[:400] for hit in recalled.get("hits", [])[:2]]

    def timed_threads(self):
        return [r for r in self.engine.store.all("thread") if r["status"] == "open" and not r["requested_at"]
                and (r.get("agreed_time") or r.get("plan_id"))]

    async def share(self, now: datetime, *, photo_keys=None, bedtime_chat=None, due_sessions=None, due_keys=None, retry_sessions=None):
        pending_photos = {}
        regular = due_sessions is None and photo_keys is None and not bedtime_chat
        retry = retry_sessions if retry_sessions is not None else set()
        config, engine = self.config.proactive, self.engine
        self.continuity.expire_threads(now)
        await self.receipts.refresh(now)
        self.settle_shares()
        if not config.enabled:
            return

        def record(outcome, reason, session="全部", score="本轮未筛选经历"):
            self.share_decisions.appendleft({"created": now.isoformat(), "at": now.strftime("%m-%d %H:%M:%S"), "session": session,
                                             "outcome": outcome, "reason": reason, "score": score, "mode": config.mode})

        private_sessions = None if config.group_enabled else await self.private_share_sessions()
        greeting_window = self.greetings.window(now)
        if bedtime_chat:
            greeting_window = {"kind": "晚安", "reason": "刚才聊得晚了，现在准备去睡了", "until": now + timedelta(minutes=3)}
        ordinary_hours = not bedtime_chat and in_hours(now.hour, config.start_hour, config.end_hour)
        if not ordinary_hours and not greeting_window:
            record("跳过", f"允许交流的时段为 {config.start_hour:02}:00 至 {config.end_hour:02}:00")
            return
        current = engine.current(now)
        pause = self.proactive_pause(now)
        if pause and pause["reason"] != "busy":
            record("跳过", pause["message"])
            return
        sessions = dict.fromkeys([*config.session_ids, *(p["session_id"] for p in engine.store.all("profile"))])
        if not sessions:
            record("跳过", "请在个人资料或额外接收列表中选择聊天流")
        if due_sessions is not None:
            sessions = [s for s in sessions if s in due_sessions]

        since = now - timedelta(hours=6)
        earliest_date = (since - timedelta(days=2)).date().isoformat()
        recent_events = [e for e in engine.store.experiences_since(earliest_date)
                         if since < engine.time(e["occurred_at"]) <= now]

        async def share_one(session):
            if bedtime_chat and session != bedtime_chat:
                return
            if photo_keys is not None and session not in photo_keys:
                return
            if private_sessions is not None and session not in private_sessions:
                record("跳过", "主动交流仅发往已选的私聊", session)
                return
            timed_only = False
            presence = self.presence.targets(session, now)
            hold = await self.presence.pause(session, now, presence)
            if hold:
                resume = engine.time(hold["expires_at"])
                hold_reason = f"对方{hold['status']}，{resume:%m-%d %H:%M} 后再考虑主动联系"
                timed_only = ordinary_hours and hold["status"] != "免打扰" and not (
                    hold["status"] == "准备睡觉" and hold["explicit_until"])
                if not timed_only:
                    record("稍后再聊", hold_reason, session)
                    return
            if ordinary_hours and not hold and not pause and config.daily_limit:
                self.receipts.waiting_mood(session, now)
            receipts = engine.store.session_receipts(session)
            replies = [engine.time(r["responded_at"]) for r in receipts
                       if r.get("responded_at") and r.get("followup") == "answered"]
            sent = engine.store.find("sharing", session) or {"id": session, "experience_ids": []}
            if any(row["session"] == session and row.get("mode") != "群聊接话" and row["outcome"] in {"MaiBot 已受理", "生成中"}
                   for row in receipts):
                retry.add(session)
                record("跳过", "上一次主动交流正在等待回执", session)
                return
            greeting = None
            if greeting_window and photo_keys is None and due_sessions is None:
                greeting = await self.greetings.candidate(session, now, greeting_window)
                receipts = engine.store.session_receipts(session)
            if not ordinary_hours and not greeting:
                record("跳过", "当前处于作息问候窗口，本聊天流暂无合适问候", session)
                return
            in_window = [e for e in recent_events if engine.visible(e, session)]
            unseen = [e for e in in_window if e["id"] not in sent["experience_ids"]]
            # 同一日程的重复记录、已分享内容的原样复述不再参与选题。
            previous = [e for e in in_window if e["id"] in sent["experience_ids"]]
            plans_sent = {e["plan_id"] for e in previous if e.get("plan_id")}
            summaries = {e["summary"].strip() for e in previous if e.get("plan_id")}
            finished = [e for e in unseen if not self.pending_share_result(e) and not e["details"].get("共同经历")
                        and e.get("plan_id") not in plans_sent
                        and not (e.get("plan_id") and e["summary"].strip() in summaries and not e["details"])]
            available = [e for e in finished if self.share_ready(e["id"], session, now, receipts)]
            state = engine.state()
            tired = state["energy"] <= 25
            resting_events = [e for e in available if tired and e["importance"] < 7]
            if tired:
                available = [e for e in available if e["importance"] >= 7]
            best = max(available, key=lambda e: (e["importance"], engine.time(e["occurred_at"])), default=None)
            threshold = config.share_threshold
            event, selection_reason = self.select_share(available, session, now)
            best = event or best
            score = (f"《{best['summary'][:48]}》{best['importance']}/10 分，门槛 {threshold} 分。{best['score_reason']}"
                     if best else "本轮没有可评分的经历")
            screening = (f"近六小时内 {len(in_window)} 条经历，{len(in_window) - len(unseen)} 条已向本聊天流请求分享，"
                         f"{len(unseen) - len(finished)} 条等待笔记或活动回顾，{len(finished) - len(available)} 条等待再次判断")
            notices = []
            wallet = engine.wallet
            for request in wallet.pending(now) if regular and ordinary_hours and not pause and not timed_only else []:
                if "wallet:" + request["id"] in sent.get("notice_ids", []):
                    continue
                if request["session"] not in ("", session) or request["source_session"] not in ("", session):
                    continue
                streams = await self.ctx.chat.get_all_streams(platform="all_platforms")
                peer = next((s for s in streams if s["stream_id"] == session), {})
                user = str(peer.get("user_id") or "")
                if user and not (peer.get("group_id") or peer.get("is_group_session")) and self.intimacy(session, user) >= 2:
                    notice = wallet.notice(request, session, user)
                    if notice:
                        notices.append(notice)
            for request in engine.store.all("money_request"):
                if request["session"] != session:
                    continue
                amount, owed = request["amount"], request["owed"]
                if request["status"] == "已还清":
                    notices.append(("repayment:" + request["id"], f"工钱到账啦，之前{request['title']}借你的{amount}{wallet.currency_name}已经还清了。", None))
                elif request["status"] == "借入" and 0 < owed < amount:
                    notices.append((f"installment:{owed}:{request['id']}", f"之前{request['title']}借你的{amount}{wallet.currency_name}，已经还了{amount-owed}，还欠你{owed}。", None))
            for item in Anniversaries(engine.store).upcoming(now.date(), session):
                if item["enabled"] and item["days_left"] == 0:
                    notices.append((f"anniversary:{item['id']}:{item['next_date']}",
                                    f"今天是{item['person']}的{item['title']}，按用户配置的{item['calendar_label']}{item['date_label']}计算。"
                                    "结合已记录的资料自然表达祝福；资料中填写了出生年份时，可以提及年龄。", None))
            for plan in sorted(engine.store.plans_in("scheduled", "active", "awaiting_confirmation"), key=lambda p: engine.time(p["start"])):
                if plan["session_id"] != session or not plan["participants"] or tool_plan(plan):
                    continue
                remaining = (engine.time(plan["start"]) - now).total_seconds() / 60
                if plan["status"] in {"scheduled", "active"} and 0 <= remaining <= self.config.continuity.reminder_minutes:
                    notices.append((f"reminder:{plan['id']}:{plan['start']}", f"共同安排即将开始：{plan['title']}。还有{math.ceil(remaining)}分钟，现在提醒对方准备。", None))
                if plan["status"] == "awaiting_confirmation" and now - engine.time(plan["end"]) <= timedelta(hours=24):
                    notices.append((f"confirmation:{plan['id']}", f"之前约好的{plan['title']}已经过了计划时间，完成情况尚未确认。可以问问对方实际进展，再根据回复更新记录。", None))
            for item in engine.store.all("thread"):
                if item["session_id"] == session and item["status"] == "open" and not item["requested_at"] and engine.time(item["due_at"]) <= now:
                    if item.get("agreed_time") or item.get("plan_id"):
                        if due_keys is not None and (item["id"], item["due_at"]) not in due_keys:
                            continue
                        review = engine.store.find("runtime", "chat_schedule:" + session)
                        if review and review.get("pending"):
                            retry.add(session)
                            continue
                    if item.get("plan_id"):
                        if self.continuity.can_report(item):
                            plan = engine.store.get("plan", item["plan_id"])
                            milestone = "已经抵达" if item["when"] == "arrival" else "已经完成"
                            if item["when"] == "completion" and plan.get("experience_id"):
                                event = engine.store.find("experience", plan["experience_id"])
                                if event and engine.visible(event, session):
                                    details = json.dumps(brief(event["details"], 120, 6), ensure_ascii=False)
                                    milestone += f"。本次经历：{event['summary'][:240]}；记录细节：{details[:480]}"
                            elif item["when"] == "task_completion":
                                scene = plan["shift_scene"]
                                milestone = f"{scene['task']}已做完：{scene['resolution']}"
                            topic = item.get("topic")
                            resume = f"回答对方原先问的「{topic}」。" if topic else ""
                            intent = (f"你对这个聊天的原话是「{item['context']}」。{resume}"
                                      f"本次进展：{milestone}；地点：{plan['location']}；日程：{plan['title']}；"
                                      f"进展发生在{item['due_at']}，现在是{now.isoformat()}，按实际间隔措辞。"
                                      "问的是结果就一句话报结果，问的是做法才讲步骤。")
                            notices.insert(0, (self.thread_key(item), intent, item))
                        continue
                    if item.get("care_user"):
                        if hold or tired or sent.get("waiting_for_reply") or not ordinary_hours:
                            continue
                        chat = engine.store.find("runtime", "chat_schedule:" + session) or {}
                        if chat.get("pending") or (chat.get("received_at") and now - engine.time(chat["received_at"]) < SHARE_REPLY_PAUSE):
                            continue
                        streams = await self.ctx.chat.get_all_streams(platform="all_platforms")
                        if not any(s["stream_id"] == session and str(s.get("user_id")) == item["care_user"]
                                   and not (s.get("group_id") or s.get("is_group_session")) for s in streams):
                            continue
                        if self.intimacy(session, item["care_user"]) < 2 or not self.continuity.can_report(item):
                            continue
                        intent = (f"对方之前说过：{item['context']}。现在是{now.isoformat()}，顺口问一句「{item['title']}」怎么样了，"
                                  "让对方自己决定要不要讲，别猜结果。")
                    elif item.get("agreed_time"):
                        intent = (f"约好的联系时间是{item['due_at']}，现在是{now.isoformat()}，已经到点。"
                                  f"现在直接兑现「{item['title']}」。当时的原话或依据：{item['context']}。"
                                  "如果约的是问对方一件事，现在就问出口；如果约的是回话，就在这条消息里回答。")
                    else:
                        intent = f"接续此前的话题：{item['title']}。已有上下文：{item['context']}。结合最近聊天跟进仍待解决的部分；已经解决时结束该话题。"
                    notices.append((self.thread_key(item), intent, item))
            for item in engine.store.all("schedule_issue"):
                if item["session_id"] == session:
                    notices.append((f"issue:{item['id']}:{item['reason']}", f"安排需要调整：{item['title']}。原因：{item['reason']}。说明当前待调整的状态。", None))
            notices = [n for n in notices if n[0] not in sent.get("notice_ids", []) and self.share_ready(n[0], session, now)]
            photos = {}
            ready = []
            for notice in notices:
                key, _, item = notice
                if photo_keys is not None and key != photo_keys[session]:
                    continue
                if item and item.get("photo_subject"):
                    photo = self.images.promised_subject(session, item["photo_subject"], engine.time(item["due_at"]), now,
                                                         context=item["context"], created=engine.time(item["created_at"]))
                    if not photo:
                        record("稍后再聊", f"等待「{item['photo_subject']}」的生活经历或可用配图", session)
                        continue
                    photos[key] = photo
                ready.append(notice)
            notices = ready
            if photo_keys is not None and not notices:
                return
            if timed_only:
                notices = [n for n in notices if (n[2] and n[2].get("agreed_time") and now < engine.time(n[2]["expires_at"]))
                           or (n[0].startswith("reminder:") and all(p["status"] != "准备睡觉" for p in presence))]
                if not notices:
                    record("稍后再聊", hold_reason, session)
                    return
            if pause:
                notices = [n for n in notices if n[2] and n[2].get("when") in {"arrival", "task_completion"} and ordinary_hours
                           and n[2].get("plan_id") == current["id"]]
                if not notices:
                    record("跳过", pause["message"], session)
                    return
            notices.sort(key=lambda n: 0 if n[2] and (n[2].get("agreed_time") or n[2].get("plan_id"))
                         else 1 if n[0].startswith(("reminder:", "confirmation:")) else 2)
            if due_sessions is not None:
                notices = [n for n in notices if n[2] and (n[2].get("agreed_time") or n[2].get("plan_id"))]
                if not notices:
                    return
            thread = notices[0][2] if notices else None
            promised = bool(ordinary_hours and thread and (thread.get("plan_id") or thread.get("agreed_time")))
            shared_notice = bool(notices and notices[0][0].startswith(("reminder:", "confirmation:")))
            if not (promised or shared_notice) or config.daily_limit == 0:
                times = self.receipts.sent_times(session, now.tzinfo)
                count = sum(at.date() == now.date() for at in times)
                if count >= config.daily_limit:
                    record("跳过", f"今日实际已发送 {count}/{config.daily_limit} 次", session)
                    return
                if times and now < (next_at := max(times) + timedelta(minutes=config.cooldown_minutes)):
                    record("跳过", f"上次实际发送在 {max(times):%H:%M}，下次可请求时间 {next_at:%m-%d %H:%M}", session)
                    return

            def recent_input():
                chat = engine.store.find("runtime", "chat_schedule:" + session) or {}
                return chat.get("received_at") and now < engine.time(chat["received_at"]) + SHARE_REPLY_PAUSE

            if not notices and not bedtime_chat:
                if replies and now < max(replies) + SHARE_REPLY_PAUSE:
                    record("接着聊", "对方刚接上上次分享，先延续当前话题", session)
                    return
                if recent_input():
                    streams = await self.ctx.chat.get_all_streams(platform="all_platforms")
                    if any(s["stream_id"] == session and not (s.get("group_id") or s.get("is_group_session")) for s in streams):
                        record("接着聊", "私聊刚收到消息，先聊眼前的事", session)
                        return
            if not ordinary_hours:
                notices, event = [], None
                shared_notice = False
            if bedtime_chat:
                thread, promised = None, False
            if not notices and sent.get("waiting_for_reply"):
                record("稍后再聊", "已经说过想念，等对方回来", session)
                return
            if greeting and self.share_ready("greeting:" + greeting["key"], session, now) and not notices and (not event or event["importance"] < 7):
                notices.append(("greeting:" + greeting["key"], greeting["intent"], None))
            else:
                greeting = None
            candidates, recipient = [], None
            personal = None
            if ordinary_hours and not notices and not hold and not tired and (not current or current["kind"] in {"rest", "leisure"}):
                personal = self.receipts.personal_turn(session, now, not event)
            if ordinary_hours and not notices and (available or personal):
                try:
                    recipient, person, user = await self.local_recipient(session)
                    candidates = self.share_candidates(available, session, now, recipient, user=user)
                    if recipient["场景"] != "私聊" or recipient.get("有效亲密度", 0) < 2 or (
                            candidates and personal and personal[0] == "问近况"):
                        personal = None
                    # 选了稍后再聊，不把同一批里更早的经历每十分钟分批再问一遍。
                    if candidates and not personal:
                        at = next((engine.time(r["created"]) for r in reversed(receipts)
                                   if r.get("candidate_ids") and r["outcome"] == "稍后再聊"), None)
                        if at and now < at + timedelta(minutes=config.retry_minutes):
                            chat = engine.store.find("runtime", "chat_schedule:" + session) or {}
                            if (not chat.get("received_at") or engine.time(chat["received_at"]) <= at) and all(
                                    engine.time(e["occurred_at"]) <= at for e in candidates):
                                record("稍后再聊", "本轮没有新的经历或来信，等到下次重新判断", session)
                                return
                    topic = "" if personal else "；".join(item["summary"][:60] for item in candidates)
                    if (personal or candidates) and not await self.add_share_memory(recipient, person, session, topic):
                        record("沿用已有资料", "原生记忆读取失败，结合关系和近期聊天继续判断", session, score)
                except (OSError, RuntimeError, ValueError) as error:
                    record("读取失败", f"分享对象资料读取失败：{error}", session, score)
                    self.ctx.logger.exception("主动分享对象资料读取失败：%s", session)
                    return
                event = candidates[0] if candidates else None
            peer = (user if personal and personal[0] == "问近况" else
                    greeting.get("peer") if greeting and greeting["kind"] == "早安" else "")
            hint = ""
            if peer:
                latest = max((engine.time(r["sent_at"]) for r in receipts if r.get("sent_at")
                              and r.get("checkin_user") == peer), default=None)
                hint = self.presence.private_hint(session, peer, now, after=latest)
            if personal:
                label, anchor, prompt = personal
                key = f"personal:{label}:{anchor}"
                if not self.share_ready(key, session, now):
                    record("稍后再聊", "这次已经考虑过了，给对方留点时间", session)
                    return
                if config.mode == "主动表达":
                    choice = await self.receipts.decide(session, [prompt + hint], now, self.config, {**recipient, "闲聊": label})
                    if not choice.send:
                        record("稍后再聊", choice.reason, session)
                        with engine.store.db:
                            engine.store.put("share_receipt", {"id": "deferred:" + uuid4().hex, "session": session,
                                "record_id": key, "notice": True, "personal": label, "created": now.isoformat(),
                                "finished_at": now.isoformat(), "mode": config.mode, "topic": label, "calls": {},
                                "outcome": "稍后再聊", "delivery": choice.reason, "reason": choice.reason})
                        return
                notices.append((key, prompt, None))
            if not notices and not event:
                reason = f"精力较低，先歇一会儿，{len(resting_events)} 条日常分享稍后再聊" if resting_events else f"没有待发提醒。{screening}"
                if best and best["importance"] >= threshold and not resting_events:
                    reason += "，近期已讲过相近内容，等有新进展再分享"
                elif best:
                    reason += "，剩余经历的最高分低于门槛"
                record("跳过", reason, session, score)
                return
            def story(item):
                when, update = story_context(engine, item, now, in_window)
                point = item.get("share_point") or item["summary"]
                prior = item.get("_previous")
                link = item.get("_topic_note", "") + (f"本聊天上次说过：{prior}。" if prior else "")
                summary = f"经过={item['summary'][:240]}；" if point != item["summary"] else ""
                details = json.dumps(brief({k: v for k, v in item["details"].items() if k != "待选"}, 120, 8), ensure_ascii=False)
                tie = item.get("_advice", "")
                if not tie and item.get("_together"):
                    tie = f"想起你们一起做过的事：{item['_together']}。"
                if item.get("_choice") and not update:
                    tie += f"还没定，想听对方的意见：{item['_choice']}。"
                return (f"来源={item['source']}；{item.get('_introduction', '')}{tie}这次={point[:160]}；本次经历发生时间={when}；{update}{link}"
                        f"{summary}细节={details[:600]}")

            def sharing_intent(item):
                text = ("像平时聊天，挑一个细节用一两句话说完，合计约40字。说清你在聊什么、为什么惦记这件事。"
                        "后续以最新结果为准，省去工序、参数和总结。"
                        + sharing_voice(decision.expectation, decision.playful)
                        + story(item) + f"分享缘由={item['score_reason'][:160]}。")
                if decision.playful and item.get("_joke"):
                    text += f"贴切时可以接你们一起玩过的梗「{item['_joke']}」。"
                if recipient["场景"] == "私聊":
                    text += "只顺着对方实际说过的话聊，不追问对方为什么还没回消息。"
                    if not (decision.image and self.config.diary.chat_images_enabled and self.config.diary.image_service_enabled):
                        text += "这次只发文字，讲当时的细节。"
                return text + context

            context = (f"当前时间={now.isoformat()}。"
                       "提到时间时按实际间隔说，拿不准就省略。一次围绕选定的一件事说。作品情节、引文和数据只用经历中有依据的细节。"
                       + ("现在有些累，表达简短自然。" if tired else "")
                       + f"接收人物近况：{json.dumps(presence, ensure_ascii=False)}。")
            if notices:
                context += f"当前活动={current['title'] if current else '空闲'}。"
                context += f"最近实际分享与回应：{json.dumps(self.receipts.context(session, now), ensure_ascii=False)}。"
            decision = None
            if notices:
                intent = notices[0][1] if promised or shared_notice or greeting else notices[0][1] + context
                if shared_notice and tired:
                    intent += "现在有些累，表达简短自然。"
            else:
                choices = [("这件事仍让你难过，想倾诉时expectation填想被安慰。" if item.get("_upset") else "")
                           + story(item) + (f"你们一起玩过的梗：{item['_joke']}。" if item.get("_joke") else "")
                           for item in candidates]
                decision = await self.receipts.decide(session, choices, now, self.config, recipient)
                event = candidates[decision.candidate - 1] if decision.send else candidates[0]
                if decision.send and event.get("_upset"):
                    decision.playful = False
                    if "expectation" not in decision.model_fields_set:
                        decision.expectation = "想被安慰"
                if decision.send and event["details"].get("待选"):
                    if (event.get("_choice") and self.open_choice(event, session, now)
                            and not story_context(engine, event, now, in_window)[1]):
                        if "expectation" not in decision.model_fields_set:
                            decision.expectation = "想听回应"
                        decision.playful = False
                    else:
                        event.pop("_choice", None)
                        if decision.expectation == "想听回应":
                            decision.expectation = "随手分享"
                intent = sharing_intent(event)
                score = f"《{event['summary'][:48]}》{event['importance']}/10 分，门槛 {threshold} 分。{event['score_reason']}"
                selection_reason = (f"从{len(candidates)}条候选中选择{self.share_activity(event)}。{decision.reason}"
                                    if decision.send else f"本轮{len(candidates)}条候选暂缓分享。{decision.reason}")
            record_id = notices[0][0] if notices else event["id"]
            topic = "经历分享"
            if notices:
                topics = {"personal": personal[0] if personal else "", "wallet": "借生活费", "repayment": "归还生活费", "installment": "归还生活费", "anniversary": "纪念日", "reminder": "共同安排提醒", "confirmation": "安排确认",
                          "thread": "话题跟进", "issue": "日程调整", "greeting": greeting["kind"] if greeting else "作息问候"}
                topic = topics[record_id.split(":", 1)[0]]
                score = f"本次处理{topic}"
                reason = f"{len(notices)} 条待发提醒，优先处理{topic}（{record_id}）"
            else:
                reason = f"{topic}：{screening}。{selection_reason}"
            row = {"at": now.strftime("%m-%d %H:%M:%S"), "session": session,
                   "record_id": record_id, "notice": bool(notices), "thread_id": notices[0][2]["id"] if notices and notices[0][2] else "",
                   "reason": reason, "score": score, "mode": config.mode,
                   "topic": notices[0][1][:400] if notices else event["summary"][:400],
                   "experience_id": event["id"] if not notices else "",
                   "share_activity": self.share_activity(event) if not notices else ""}
            if personal:
                row.update(personal=personal[0], topic=personal[0])
                bond = "亲密" if recipient["有效亲密度"] >= 3 else "亲近"
                intent = f"你和对方很{bond}。{personal[2]}"
            if hint:
                row["checkin_user"] = peer
                intent += hint

            def still_waiting():
                if personal:
                    return (self.receipts.personal_turn(session, now, not event) == personal
                            and all(r["status"] == "空闲" for r in self.presence.targets(session, now)))
                return recipient["场景"] != "私聊" or not recent_input()

            # 选题和撰写都可能横跨一次新来信。约定、提醒仍走各自的核对。
            if (personal or not notices) and not still_waiting():
                record("接着聊", "对方的近况或聊天有了变化", session)
                return
            if greeting:
                row.update(greeting_key=greeting["key"], greeting_kind=greeting["kind"], topic=greeting["kind"],
                           greeting_hint=greeting["hint"],
                           greeting_until=greeting["until"], score="作息问候，按近期互动与关系判断")
            if promised or shared_notice:
                row["plan_promise"] = True
            if not notices:
                plan = engine.store.find("plan", event.get("plan_id", "")) or {}
                if decision.send and event.get("_introduction"):
                    row["circle_id"] = circle.identity(event)
                    if recipient["场景"] == "私聊":
                        row["circle_peer"] = user
                subject = event["details"].get("作品") or plan.get("subject")
                if subject and plan.get("kind") in {None, "leisure", "study"}:
                    row["share_subject"] = subject[:100]
                if decision.send and decision.playful:
                    row["playful"] = True
                if decision.send and event.get("_advice_id"):
                    row["advice_id"] = event["_advice_id"]
                elif decision.send and (event.get("_together") or decision.playful and event.get("_joke")):
                    row["moment_id"] = event["_moment_id"]
                if decision.send and (event.get("_choice") or row.get("moment_id") or row.get("advice_id")):
                    row["share_peer"] = user
                if decision.send and "麦麦的性格" in recipient:
                    row["expectation"] = decision.expectation
                    if decision.expectation != "随手分享":
                        intent += f"这次{decision.expectation}，按你平时和对方相处的口气说。"
                row["image_requested"] = decision.image and self.config.diary.chat_images_enabled and self.config.diary.image_service_enabled
                row["share_reason"] = decision.reason
                if not decision.send:
                    row["topic"] = "；".join(item["summary"][:100] for item in candidates)
                    record("稍后再聊", decision.reason, session, score)
                    with engine.store.db:
                        engine.store.put("share_receipt", {**row, "id": "deferred:" + uuid4().hex,
                            "created": now.isoformat(), "finished_at": now.isoformat(), "calls": {},
                            "candidate_ids": [item["id"] for item in candidates],
                            "outcome": "稍后再聊", "delivery": decision.reason})
                    return
            if thread and thread.get("photo_subject"):
                subject = thread["photo_subject"]
                event = photos[record_id]
                previous = [r for r in engine.store.session_receipts(session) if r["record_id"] == record_id]
                if config.mode == "主动表达" or any(r.get("photo_intro") for r in previous):
                    receipt = await self.send_promised_photo(row, event, thread, now)
                    self.settle_shares()
                    if (receipt.get("sent_at") and config.mode == "主动表达" and not only_picture(thread["context"])
                            and not any(r.get("photo_intro") for r in previous)):
                        caption = await short_reply(self.ctx, session, f"刚发了约好的照片，画面是{event['summary'][:160]}。随口说说其中一个细节。")
                        if caption and (await send_details(self.ctx, caption, session))["sent"]:
                            with engine.store.db:
                                engine.store.put("share_receipt", {**engine.store.get("share_receipt", receipt["id"]), "sent_text": caption})
                    return
                row["photo_intro"] = True
                row["photo_caption"] = f"这次要发的「{subject}」照片拍的是：{event['summary'][:160]}。照片稍后送达，配文只说画面里的一个细节。"
                intent = f"约定原话：{thread['context']}。{row['photo_caption']}对方只要照片时直接静默。"
            if bedtime_chat and (self.greetings.active(now) or self.greetings.replies):
                return
            if config.mode == "主动表达" or shared_notice:
                await self.receipts.express(session, intent, row, now,
                    can_report=still_waiting if personal or not notices else self.continuity.can_report)
            else:
                try:
                    if row.get("photo_intro"):
                        instruction = "需要配文时简短回复，只要照片时选择 stop。"
                    elif thread and thread.get("agreed_time"):
                        instruction = "这一轮专门赴这个约。把约好的事办完，回信只说这一件事，一句完整的话就收住。聊天历史中的旧话题留给后续对话。"
                    elif promised:
                        instruction = "现在请用 reply 兑现这条约定。这次只接上约好的话题，答完就结束本轮。"
                    elif personal:
                        instruction = ("现在已经到了主动联系的时机，上次由你收尾也可以开口。"
                                       "本轮只选一次：用 reply 说一句，或用无参数 wait 静默结束。后续时机由麦织处理。")
                    elif not notices and recipient["场景"] == "私聊":
                        instruction = ("有值得接着聊的进展或想告诉对方的小事时，用 reply 聊这一件，发完就停。"
                                       "对方在忙、话题重复或只剩例行汇报时可以选择沉默。")
                    elif greeting:
                        instruction = "现在只做一次选择，合适就用 reply 说一句问候，只接一个话题，或者用 stop 保持安静。"
                    else:
                        instruction = "结合当前对话判断是否适合开口，可以选择沉默。"
                    result = await self.ctx.maisaka.proactive.trigger(
                        session, intent + instruction,
                        reason="MaiWeave 生活跟进", metadata={"maiweave_record_id": record_id})
                    if not result["success"]:
                        raise RuntimeError(result.get("error") or "主动交流请求失败")
                except Exception as error:
                    record("请求失败", f"{reason}。MaiBot 返回：{error}", session, score)
                    with engine.store.db:
                        engine.store.put("share_receipt", {**row, "id": "failed:" + uuid4().hex, "created": now.isoformat(), "finished_at": datetime.now(now.tzinfo).isoformat(), "outcome": "请求失败", "delivery": str(error), "calls": {}})
                    raise
                self.receipts.accept(result["task_id"], row, now)
                if row.get("photo_intro"):
                    pending_photos[session] = result["task_id"]
            self.settle_shares()

        # 到点约定排在前面。各聊天流独立处理，限制同时占用的模型请求。
        urgent = {r["session_id"] for r in self.timed_threads() if engine.time(r["due_at"]) <= now}
        ordered = sorted(sessions, key=lambda key: key not in urgent)
        slots = asyncio.Semaphore(3)

        async def deliver(key):
            async with slots:
                try:
                    await share_one(key)
                except Exception as error:
                    if len(ordered) == 1:
                        raise
                    record("请求失败", f"本次交流失败：{type(error).__name__}", key)
                    self.ctx.logger.exception("主动交流失败：%s", key)

        await asyncio.gather(*(deliver(key) for key in ordered))
        if regular:
            await self.share_images(now, private_sessions)
        return pending_photos

    async def send_promised_photo(self, row, event, thread, now):
        store = self.engine.store
        receipt = {**row, "id": "photo:" + uuid4().hex, "experience_id": event["id"], "created": now.isoformat(),
                   "outcome": "生成中", "calls": {}, "delivery": "正在准备约好的照片"}
        with store.db:
            store.put("share_receipt", receipt)
        try:
            result = await self.images.send(event["id"], row["session"], now, share_id=row["record_id"],
                                            framing=thread["photo_subject"], since=self.engine.time(thread["due_at"]))
            receipt.update(outcome="实际已发送", delivery="照片已送达", image_delivery="已发送", sent_at=result["sent_at"],
                           image_message_id=result["message_id"], message_id=result["message_id"])
        except asyncio.CancelledError:
            receipt.update(outcome="发送失败", delivery="图片发送中断")
            raise
        except Exception as error:
            receipt.update(outcome="发送失败", delivery=str(error))
            self.ctx.logger.exception("约好的照片发送失败")
        finally:
            receipt["finished_at"] = receipt.get("sent_at") or datetime.now(now.tzinfo).isoformat()
            with store.db:
                store.put("share_receipt", receipt)
        return receipt

    async def private_share_sessions(self):
        streams = await self.ctx.chat.get_all_streams(platform="all_platforms")
        return {s["stream_id"] for s in streams if not (s.get("group_id") or s.get("is_group_session"))}

    async def share_images(self, now, private_sessions=None):
        if not self.config.diary.chat_images_enabled or not hasattr(self, "images"):
            return
        if not self.config.proactive.group_enabled and private_sessions is None:
            private_sessions = await self.private_share_sessions()
        for row in self.engine.store.all("share_receipt"):
            if private_sessions is not None and row["session"] not in private_sessions:
                continue
            if not row.get("image_requested") or row.get("image_delivery") or row["outcome"] != "实际已发送":
                continue
            sent_at = self.receipts.time(row["sent_at"], now.tzinfo)
            if now - sent_at >= timedelta(minutes=30):
                with self.engine.store.db:
                    row.update(image_delivery="已跳过", image_reason="分享已发出满 30 分钟")
                    self.engine.store.put("share_receipt", row)
                continue
            if await self.presence.pause(row["session"], now):
                continue
            row["image_delivery"] = "发送中"
            with self.engine.store.db:
                self.engine.store.put("share_receipt", row)
            try:
                result = await self.images.send(row["experience_id"], row["session"], now, share_id=row["id"],
                                                since=sent_at)
                row.update(image_delivery="已发送", image_message_id=result["message_id"])
            except Exception as error:
                row.update(image_delivery="发送失败", image_error=str(error))
                self.ctx.logger.exception("主动分享配图失败")
            finally:
                with self.engine.store.db:
                    latest = self.engine.store.get("share_receipt", row["id"])
                    latest.update({key: value for key, value in row.items() if key.startswith("image_")})
                    self.engine.store.put("share_receipt", latest)
