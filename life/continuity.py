"""具体活动结果、语义习惯、阶段目标和持续事项。"""

import asyncio
import hashlib
import json
import re
from datetime import timedelta
from difflib import SequenceMatcher

from .scenes import (CHAT_BOUNDARY, EVENTS, HOME_NAMES, event_hint, event_tone, imagined_contact, local_detail,
                     lookup_target, meal_here, recent_checks, story_words, trip_only, usable_experience)
from ..core.engine import uid
from ..core.models import ActivityAssessment, ActivityOutcome, GoalOutline, ShiftScene, SCORE_GUIDE, photo_topic
from ..integrations.usage import generate
from ..integrations.chat_context import brief, select_fields


class Continuity:
    def __init__(self, engine, context, config, world=None):
        self.engine, self.ctx, self.config, self.world = engine, context, config, world
        with engine.store.db:
            for record in engine.store.all("reflection"):
                if record["status"] == "生成中":
                    record.update(status="失败", error="上次活动回顾随插件停止而中断")
                    engine.store.put("reflection", record)
            for goal in engine.store.all("goal"):
                if goal.get("outline_status") == "分解中":
                    goal.update(outline_status="失败", outline_error="上次目标分解随插件停止而中断")
                    engine.store.put("goal", goal)

    async def ask(self, prompt, model, feature):
        return await generate(self.ctx, self.engine.store, self.config, feature, prompt, model)

    async def work_background(self):
        persona = await self.ctx.config.get("personality")
        if isinstance(persona, dict):
            persona = select_fields(persona, ("personality", "behavior_style"))
        return f"人设={json.dumps(brief(persona, 350, 3), ensure_ascii=False)}；生活背景={self.config.life.background[:400]}"

    @staticmethod
    def eaten(action):
        """meal 已经吃过，只去掉让同一顿饭再吃一次的念头。"""
        return bool(re.search(r"接着用餐|继续用餐|^(?:接着|继续|准备|趁热|现在|坐下来|马上|开始).{0,6}吃(?:掉|完|饭|刚|这|那|做|午|早|晚)", action)
                    and not re.search(r"明[天早晚日]|下次|下[一顿餐]|饭后|吃完[后再去]|吃过[后再去]", action))

    def used_preparation(self, previous, title, candidates, now):
        """做饭明确用上刚备好的菜时，补上省略的接续编号。"""
        if (previous.get("food") != "备料" or previous.get("session_id") or not previous.get("experience_id")
                or now - self.engine.time(previous["end"]) > timedelta(hours=1)
                or not re.search(r"备好|切好|洗好|刚备", title)):
            return ""
        common = story_words(previous.get("subject"), previous["title"]) & story_words(title)
        if not common - {"备好", "切好", "洗好", "刚备", "厨房", "午饭", "晚饭", "早饭"}:
            return ""
        return next((r["id"] for r in candidates if r.get("experience_id") == previous["experience_id"]
                     and r["kind"] == "cook" and not (r.get("session_id") or r.get("goal_id") or r.get("hourly_pay"))), "")

    def memories(self, now, session=None):
        """随手留下的打算逐渐淡出，保留原经历、作品进度和明确约定。"""
        places = None
        for row in self.engine.store.all("activity_memory"):
            if session is not None and not self.engine.visible(row, session):
                continue
            if any(imagined_contact(row.get(k)) for k in ("activity", "subject", "next_action")):
                continue
            if row.get("completed") and not row.get("next_date") and not row.get("hourly_pay") and row.get("updated_at"):
                hours = 12 if row.get("kind") in {"meal", "rest"} else 48
                if now - self.engine.time(row["updated_at"]) > timedelta(hours=hours):
                    continue
            action = row.get("next_action", "")
            if action and not (row.get("session_id") or row.get("goal_id") or row.get("hourly_pay")):
                # 旧版留下的纯赶路念头不再进入候选，保留作品、经历和原记录。
                if places is None:
                    places = [p["name"] for p in self.engine.store.all("place")] + list(HOME_NAMES)
                if trip_only(action, places):
                    action = ""
                    row = {**row, "next_action": "", "next_date": None}
            if (row.get("kind") == "meal" and action and not row.get("hourly_pay")
                    and (not row.get("next_date") or row["next_date"] == row.get("updated_at", "")[:10])
                    and self.eaten(action)):
                continue
            if (action and not row.get("session_id") and not row.get("hourly_pay")
                    and row.get("kind") in {"leisure", "study"} and row.get("updated_at")
                    and (row.get("next_date") or row["updated_at"][:10]) < now.date().isoformat()
                    and (row.get("next_date") or re.search(r"今天|今早|当日|今晚", action))
                    and lookup_target(action, row.get("subject"))):
                continue
            yield row

    def open_continuations(self, now, session=None, *, postponed=None):
        engine = self.engine
        memories = [r for r in self.memories(now, session) if r.get("next_action")
                    and r.get("kind") in {"study", "work", "leisure", "rest", "cook", "meal", "social"}
                    and not (r.get("completed") and r["next_action"] == r.get("details", {}).get("接续缘由"))
                    and (not r.get("next_date") or r["next_date"] <= now.date().isoformat())]
        if not memories:
            return []
        linked = engine.store.continuation_plans()
        arranged = {p["continuation_id"] for p in linked
                    if p["status"] in {"scheduled", "active", "paused", "blocked", "awaiting_confirmation"}}
        used = {(p["continuation_id"], p["continuation_experience_id"]) for p in linked
                if p["status"] == "completed" and p.get("continuation_experience_id")}
        for plan in linked:
            if plan["status"] == "completed" and not plan.get("continuation_experience_id"):
                memory = engine.store.find("activity_memory", plan["continuation_id"])
                if (memory and memory.get("experience_id") != plan.get("experience_id")
                        and engine.time(memory["updated_at"]) <= engine.time(plan["end"])):
                    used.add((memory["id"], memory.get("experience_id")))
        remaining, checks = [], set()
        for row in sorted(memories, key=lambda r: r["updated_at"], reverse=True):
            if row["id"] in arranged or (row["id"], row.get("experience_id")) in used:
                continue
            if not row.get("session_id") and not row.get("hourly_pay") and row["kind"] in {"leisure", "study"}:
                target = lookup_target(row["next_action"], row.get("subject"))
                if target:
                    if postponed is None:
                        postponed = recent_checks(engine.store.plans_in("completed"), now, engine.time)
                    if target in checks or target in postponed:
                        continue
                    checks.add(target)
            remaining.append(row)
        # 有实际进度或日期的事优先占用有限名额，避免被刚做完的零碎小事挤掉。
        return sorted(remaining, key=lambda row: (
            bool(not row.get("completed") or row.get("next_date") or row.get("hourly_pay")),
            engine.time(row["updated_at"])))[-12:]

    def close_continuation(self, candidate, session, now):
        """聊天只收掉这次提过的打算。等待模型期间已变更或已排入日程的事项保留。"""
        store = self.engine.store
        with store.db:
            current = store.find("activity_memory", candidate["id"])
            if current != candidate or not self.engine.visible(current, session):
                return
            if any(p["continuation_id"] == candidate["id"] and p["status"] != "cancelled"
                   and (p["status"] != "completed" or p.get("continuation_experience_id") == current.get("experience_id"))
                   for p in store.continuation_plans()):
                return
            store.put("activity_memory", {**current, "next_action": "", "updated_at": now.isoformat()})

    def context(self, session, now):
        store = self.engine.store
        return {
            "preferences": [r for r in store.all("preference") if self.engine.visible(r, session)],
            "threads": [r for r in store.all("thread") if r["status"] == "open" and self.engine.visible(r, session)],
            "effects": [r for r in store.all("effect") if r["status"] == "active" and self.engine.time(r["expires_at"]) > now
                        and r["session_id"] in {"", session} and not (r.get("plan_id") and imagined_contact(r["reason"]))],
            "continuations": list(self.memories(now, session))[-12:],
        }

    def chat_arrangements(self, now):
        """自主安排共用角色约定，聊天详情仍按来源聊天流展示。"""
        rows = [r for r in self.engine.store.all("chat_arrangement") if r.get("type") == "chat_schedule"
                and r["status"] == "active" and self.engine.time(r["expires_at"]) > now]
        return [{k: r[k] for k in ("title", "starts_at", "expires_at", "blocked_kinds")}
                for r in sorted(rows, key=lambda r: r["starts_at"])[:12]]

    async def process(self, now):
        """每轮处理少量新记录；模型请求按重试规则执行，结果保存在页面。"""
        store = self.engine.store
        current = self.engine.current(now)
        if (self.config.continuity.outcomes_enabled and current
                and (current["kind"] == "work" or current["kind"] == "study" and current.get("routine_id"))
                and not current.get("book_id") and not current.get("research_query")
                and current["status"] == "active" and current["simulation"] and not current["participants"]
                and not current.get("shift_scene")
                and (not current.get("shift_retry_at") or self.engine.time(current["shift_retry_at"]) <= now)):
            await self.start_shift(current, now)
        if self.config.continuity.goal_planning:
            pending = [g for g in store.all("goal") if g["status"] == "active" and not g.get("steps")
                       and g.get("outline_status", "待分解") in {"待分解", "失败"}
                       and (not g.get("outline_retry_at") or self.engine.time(g["outline_retry_at"]) <= now)]
            if pending:
                await self.outline(pending[0]["id"], now)
        pending = [p for p in store.all("plan") if p["status"] == "completed" and not p.get("book_id") and p["kind"] not in {"travel", "sleep", "diary"}
                   and (not p.get("research_query") or (store.find("research_task", p["id"]) or {}).get("status") in {"资料就绪", "无资料"})
                   and 0 <= (now - self.engine.time(p["end"])).total_seconds() < self.config.rhythm.learning_days * 86400
                   and ((record := store.find("reflection", p["id"])) is None or
                        (record["status"] == "失败" and (not record.get("retry_at") or self.engine.time(record["retry_at"]) <= now)))]
        for plan in pending[:3]:
            await self.reflect(plan["id"], now)

    def scene_event(self, plan, now):
        """班内只在开工时取一次情景。自主活动用实际时长，离线补记不补扣心情。"""
        kind = plan["kind"]
        shift = kind == "work" or (kind == "study" and bool(plan.get("routine_id")))
        if (not self.config.continuity.outcomes_enabled or not plan["simulation"] or plan["participants"]
                or any(change.get("action") == "record_completion" for change in plan.get("changes", []))
                or not (plan["autonomous"] or shift and plan.get("routine_id"))):
            return "", ""
        end = self.engine.time(plan["end"])
        minutes = ((end - self.engine.time(plan["start"])).total_seconds() if shift else plan["elapsed_seconds"]) / 60
        if (kind not in {"leisure", "social", "cook", "meal", "study", "work"}
                or minutes < (30 if kind == "leisure" else 20)
                or now - end > timedelta(hours=1) or plan.get("research_query") or plan.get("book_id")
                or plan.get("decision", {}).get("source") in {"晨起洗漱", "睡前收尾"}
                or kind == "meal" and self.engine.wallet.at_home(plan["location"])):
            return "平常", ""
        store = self.engine.store
        weather = None
        if self.world and self.config.world.weather_enabled and any(
                p["name"] == plan["location"] and p["outdoor"] for p in store.all("place")):
            weather = self.world.cached_weather(now)
            if weather and (weather["stale"] or self.engine.time(weather["retrieved_at"]) > now):
                weather = None
        tone = event_tone(plan["id"], self.engine.state(), store.all("effect"), now,
                          outdoors_bad=bool(weather and not weather["outdoor_suitable"]),
                          long_shift=self.engine.long_shift(plan))
        return tone, f"室外天气为{weather['label']}。" if weather else ""

    async def start_shift(self, plan, now):
        store = self.engine.store
        with store.db:
            plan = store.get("plan", plan["id"])
            if plan["status"] != "active" or plan.get("shift_scene"):
                return
            plan["shift_retry_at"] = (now + timedelta(minutes=5)).isoformat()
            store.put("plan", plan)
        background = await self.work_background()
        place = next((p for p in store.all("place") if p["name"] == plan["location"]), {})
        shifts = [p for p in self.engine.plans(plan["session_id"]) if p["kind"] == plan["kind"] and p["status"] == "completed"
                  and p["session_id"] == plan["session_id"] and p.get("routine_id") == plan.get("routine_id")
                  and (plan.get("routine_id") or p["title"] == plan["title"])]
        # 任务只接上次留下的步骤，早几班的见闻可以有后续。
        shifts.sort(key=lambda p: self.engine.time(p["end"]), reverse=True)
        last = shifts[0] if shifts else {}
        last_scene = last.get("shift_scene") or {}
        if not last_scene.get("done"):
            last_scene = {}
        carry = local_detail(last_scene.get("next_shift", ""))
        past = []
        history = ""
        if not carry:
            recent = [p for p in shifts if (p.get("shift_scene") or {}).get("done")
                      and p["location"] == plan["location"] and not imagined_contact(p["shift_scene"].get("resolution"))
                      and timedelta() <= now - self.engine.time(p["end"]) < timedelta(days=7)]
            # 先排除讲完的小插曲和它的后续，再给模型最近三条可接续的经历。
            continued = {p["shift_scene"].get("previous_experience_id") for p in recent}
            past = [p for p in recent if p.get("experience_id") not in continued
                    and not p["shift_scene"].get("previous_experience_id")][:3]
            if past:
                scenes = ["；".join(filter(None, (p["shift_scene"]["resolution"][:80],
                                                p["shift_scene"].get("later", "")[:70]))) for p in past]
                history = (
                    f"以下是过去已经发生的事（从1编号）：{json.dumps(scenes, ensure_ascii=False)}。"
                    "先排除已经发生过的插曲。同样的难题、处理和结局，即使换了物件或人物也算重复。今天可以只是安静地做完分内事，related_shift填0。只有上次的事带来新结果时，才填对应序号并写清变化。"
                )
        people = self.people_here(plan)
        if people:
            faces = [(r["details"]["遇见的人"], r["details"]["互动"][:60]) for r in people]
            history += (f"这里最近见过的人和当时的来往：{json.dumps(faces, ensure_ascii=False)}。"
                        "如果今天的事正好和某人有关，可以让彼此认出来，沿用原称呼，从上次知道的细节接着聊。"
                        "先做这班该做的事，别把过去的来往再演一遍，也不用特意安排谁出现。")
        offer = store.find("activity_memory", plan.get("continuation_id", ""))
        available = max(1, int((self.engine.time(plan["end"]) - now).total_seconds() / 60))
        long_shift = self.engine.long_shift(plan) and available >= 120
        prompt = (
            "模拟麦麦现在手头的事。以本次排班或零工约定为准。人设里已有的职业、经验和做事习惯帮助确定具体任务、熟练程度和所需时间。"
            "固定班次先看日常身份和岗位交付物；在家办公也按职业处理单位或客户的事，所在房间只提供环境。"
            "人设里的旧身份与当前岗位冲突时沿用排班身份。零工看本次约定。职业未知时只描述这一次的差事。"
            "先看今天谁会用到她做的东西。面对顾客、同事、学生时，从对方具体的需求和动作写起，写出她怎么接、对方又怎么做。"
            "按岗位、学段和场所写人物，用身份或特征称呼，不套用聊天对象。独立任务可以独自完成。"
            f"{CHAT_BOUNDARY}"
            f"{history}"
            "同类工作可以照常做，细节写她实际注意到的事。一次平常的来往就够了，不必总从遇到问题写到得到认可。"
            "输出JSON：task写眼下要做什么，situation选日常、返工、赶工、受委屈；"
            "load按这段任务实际占用的体力和注意力选常规、持续用力、高度专注、密集沟通。普通脑力活动或偶尔交谈选常规。"
            "detail只写此刻已经发生的事，之后才知道的结果留在resolution。遇到人为难写对方的身份、原要求和具体举动。熟人沿用已有经历。"
            "task和detail各用一句话，最多80字。minutes是做完所需分钟数。deadline_minutes填距约定交付的正整数分钟，没约定填null。"
            "resolution用80字以内写最值得记住的结果，交代小插曲的来由和结局，常规收尾简记即可。"
            "payoff按实际收尾选：普通完成填平常；解决了难题、看见成果且确实高兴填有成就感；有人分担了具体工作填有人搭手。把缘由写在resolution里。"
            f"日常身份={(store.find('runtime', 'occupation') or {}).get('name', self.config.life.occupation or '未设定')}；"
            f"班次={plan['title']}，地点={plan['location']}，缘由={plan['motivation']}，"
            f"地点说明={place.get('description', '')[:120]}；现在={now:%Y-%m-%d %H:%M}，剩余{available}分钟；{background}；"
            f"零工约定={(offer or {}).get('next_action', '')[:160]}；"
            f"本次类型={'课程或课题学习，按学生身份写课堂进度' if plan['kind'] == 'study' else '工作'}。"
            f"上次明确留给这次的事={carry or '无'}。"
            + (f"上次已完成={local_detail(last_scene['resolution'])}。" if carry else "")
            + "有遗留时沿用原对象和约定，从那个步骤往下做。next_shift只写确实留给下次同一班或课的未完步骤，多数时候填空字符串。"
        )
        if long_shift:
            prompt += ("这是一整段长班。minutes和resolution只算眼前这件事。后面还够一小时，另用later写班次后段的一幕，80字内。"
                       "服务或协作岗位优先写一次具体来往，比如有人实际用到先前的成果，两人据此做了什么。独立岗位写后续进展。"
                       "只写这个岗位里自然会发生的事，沿用人物称呼。不重复前一幕，不另设班次、报酬、承诺或突发事件。没有新进展留空。")
        tone, weather = self.scene_event(plan, now)
        prompt += weather + event_hint(tone, shift=True) if tone else "多数班次写日常。"
        scene = (await self.ask(prompt, ShiftScene, "班内情景")).model_dump()
        scene["task"] = local_detail(scene["task"]) or plan["title"]
        scene["detail"] = local_detail(scene["detail"])
        scene["resolution"] = local_detail(scene["resolution"]) or scene["task"]
        scene["next_shift"] = local_detail(scene["next_shift"])
        index = scene.pop("related_shift") or 0
        related = last if carry else past[index - 1] if 1 <= index <= len(past) else None
        if related and related.get("experience_id"):
            scene["previous_experience_id"] = related["experience_id"]
        if carry:
            scene["carried_from"] = carry
        current = store.get("plan", plan["id"])
        if (current["status"] != "active" or current.get("shift_scene")
                or any(current[k] != plan[k] for k in ("kind", "title", "location", "start", "end"))):
            return
        at = max(now, self.engine.time(self.engine.state()["updated_at"]))
        left = (self.engine.time(current["end"]) - at).total_seconds()
        if left <= 0:
            return
        deadline = scene.pop("deadline_minutes")
        seconds = min(left, scene.pop("minutes") * 60)
        scene.update(started_at=at.isoformat(), finish_elapsed=current["elapsed_seconds"] + seconds,
                     deadline=(at + timedelta(minutes=deadline)).isoformat() if deadline else "", done=False)
        later = local_detail(scene.pop("later") or "").strip()[:120]
        if (long_shift and left - seconds >= 3600 and later
                and later not in (scene["task"], scene["detail"], scene["resolution"])):
            # 一次生成。用首件事完成后剩余工时的中点，暂停时一起顺延。
            scene["pending_later"] = {"elapsed": scene["finish_elapsed"] + (left - seconds) / 2, "text": later}
        mood, stress = {"返工": (-2, 3), "赶工": (0, 3), "受委屈": (-5, 4)}.get(scene["situation"], (0, 0))
        hours = 48
        if tone:
            # 开工时只结算已经遇到的事。高兴或有人搭手仍等实际收尾。
            impact = EVENTS.get(tone)
            if impact and impact.mood < 0 and scene["situation"] != "日常" and scene["detail"]:
                mood, stress, hours = impact.mood, impact.stress, impact.hours
            else:
                scene["situation"] = "日常"
                mood, stress = 0, 0
            if tone != "惊喜":
                scene["payoff"] = "平常"
            scene["recovery_mood"] = -mood // 2
        if deadline and deadline * 60 <= seconds + 300:
            stress += 2
        scene["relief"] = min(3, stress)
        with store.db:
            current.pop("shift_retry_at", None)
            current["shift_scene"] = scene
            store.put("plan", current)
            if stress:
                self.engine.affect(mood, stress, scene["detail"] or scene["task"], at, duration_hours=hours,
                                   session=current["session_id"], plan_id=current["id"])

    def people_here(self, plan):
        """只认同一地点、同一生活范围里真正有过来往的人，保留最近一次互动。"""
        if not plan.get("location"):
            return []
        recent = {}
        for row in self.engine.store.encounters(plan["session_id"], self.engine.time(plan["start"]), plan["location"]):
            if usable_experience(row) and not row["details"].get("共同经历"):
                recent.setdefault(row["details"]["遇见的人"], row)
        return list(recent.values())[:3]

    def encounter_prompt(self, plan):
        """先在班内决定谁出现，收尾时只认回已经登场的人。"""
        place = plan.get("location")
        if not place or plan["kind"] not in {"social", "meal", "leisure", "study", "work"}:
            return "", []
        if not plan.get("shift_scene") and any(r["id"] in {"home", "kitchen", "bedroom"} and r["name"] == place
               for r in self.engine.store.all("place")):
            return "", []
        prompt = ("有来往时，在details中写「遇见的人」（简短身份和能认出此人的特征）和「互动」（对方做了什么、你怎么接的）。"
                  "人物属于生活场景，用身份称呼，和真实聊天对象分开。")
        past = self.people_here(plan)
        if scene := plan.get("shift_scene"):
            prompt += "只提取班内已有的来往，沿用班内的称呼。"
            actual = self.shift_story(scene)
            past = [r for r in past if r["details"]["遇见的人"] in actual]
        else:
            prompt += ("日程只记了要做什么，请补出现场。在有人接待、点餐、挑东西、请教或协作的场合，"
                       "从在场另一个人的角度想一件眼前的小事，让对方先有一个具体动作或偏好，写出两人怎样相互影响。"
                       "把这一来一回写进结果，略过例行的付款流程。路过、自助或独自做事时可以没有互动。")
        if past:
            previous = [(r["details"]["遇见的人"], r["details"]["互动"][:90]) for r in past]
            prompt += (f"这里近七天遇到过（从1编号）：{json.dumps(previous, ensure_ascii=False)}。"
                       "重访时优先想想上回那个人今天在忙什么。上次知道的事不用再问，接着具体物件或选择说今天的变化。"
                       "确实认出同一人且事情有新进展时才沿用原称呼并在顶层填related_encounter序号，别放进details。"
                       "仅职业相同、重复上回的问答或没有新进展都填0。")
        return prompt, past

    @staticmethod
    def shift_story(scene):
        keys = ("task", "detail", "resolution", "later") if scene.get("done") else ("task", "detail")
        return " ".join(scene.get(k, "") for k in keys)

    @staticmethod
    def work_title(plan, result):
        actual = result.activity + " " + result.summary
        if not re.search(r"观影|电影|追剧|看剧|观看|听歌|听曲|听音|专辑|读书|阅读|翻阅|散文|小说", actual):
            return
        if re.search(r"挑选|选片|没(?:有)?(?:看|读|听)|没选|片单|书单", actual):
            return
        titles = {s.strip() for s in re.findall(r"《([^《》\n]{1,100})》", plan["title"] + " " + result.summary)}
        if len(titles) == 1:
            title, = titles
            if title and not imagined_contact(title) and (not result.subject or title in result.subject):
                return title

    async def reflect(self, plan_id, now):
        store = self.engine.store
        plan = store.get("plan", plan_id)
        if plan["status"] != "completed" or plan["kind"] in {"travel", "sleep", "diary"}:
            raise ValueError("请选择已完成的非睡眠、非出行活动")
        if plan.get("book_id"):
            return {"status": "阅读笔记由书架整理", "book_id": plan["book_id"]}
        research = store.find("research_task", plan_id) if plan.get("research_query") else None
        if research and research["status"] == "无资料":
            research = None
        elif plan.get("research_query") and (not research or research["status"] not in {"资料就绪", "已完成"}):
            return {"status": "等待联网资料"}
        event = store.get("experience", plan["experience_id"])
        continuation = store.get("activity_memory", plan["continuation_id"]) if plan.get("continuation_id") else None
        prior_event = store.find("experience", continuation["experience_id"]) if continuation else None
        old = store.find("reflection", plan_id)
        if old and old["status"] in {"已完成", "生成中"}:
            return old
        simulated = event["source"] == "simulated" and not plan["participants"]
        enrich = simulated and (self.config.continuity.outcomes_enabled or bool(research)) and event["revision"] == 1
        if not enrich and not self.config.continuity.semantic_learning:
            if plan.get("goal_step_id") and not self.config.continuity.outcomes_enabled:
                self.engine.progress_stage(plan, 1, "已完成活动；具体结果生成已关闭")
            return {"status": "已关闭"}
        record = {"id": plan_id, "session_id": plan["session_id"], "title": plan["title"], "status": "生成中", "error": "", "at": now.isoformat()}
        with store.db:
            store.put("reflection", record)
        memories = list(self.memories(now, plan["session_id"]))
        meanings = list(dict.fromkeys(r["activity"] for r in memories))
        history = [select_fields(r, ("summary", "source", "occurred_at")) for r in store.recent_life(plan["session_id"])
                   if usable_experience(r) and r["id"] not in {event["id"], (prior_event or {}).get("id")}][:4]
        goal = store.get("goal", plan["goal_id"]) if plan["goal_id"] else None
        goal_context = select_fields(goal or {}, ("title", "target_sessions", "completed_sessions"))
        if goal and plan.get("goal_step_id"):
            goal_context["step"] = next((s for s in goal.get("steps", []) if s["id"] == plan["goal_step_id"]), None)
        plan_context = select_fields(plan, ("title", "kind", "food", "start", "end", "location", "motivation", "participants"))
        tone, weather = self.scene_event(plan, now) if enrich and not plan.get("shift_scene") else ("", "")
        impact = EVENTS.get(tone)
        if impact:
            plan_context["本次插曲"] = weather + impact.feeling
        event_fields = ("summary", "source", "details", "occurred_at")
        related = [select_fields(r, ("activity", "subject", "next_action")) for r in sorted(memories, key=lambda r: r.get("updated_at", ""))
                   if r.get("kind") == plan["kind"] and r["id"] != plan.get("continuation_id") and not plan.get("shift_scene")][-4:]
        prompt = (
            "整理角色这次活动的结果，输出 JSON 对象。activity 按本次主要动作归类，画画归绘画、折纸归手工，只收拾画具、书本都归整理收纳；"
            "subject 填具体作品或对象名称。看、读、听了哪部作品，沿用这次选定的名字写进subject和summary。只挑选或未确定时留空。同义活动沿用已有类别。"
            f"已有类别：{json.dumps(meanings, ensure_ascii=False)}；活动：{json.dumps(plan_context, ensure_ascii=False)}；"
            f"现有经历：{json.dumps(select_fields(event, event_fields), ensure_ascii=False)}；目标：{json.dumps(goal_context, ensure_ascii=False)}；"
            f"最近经历：{json.dumps(brief(history, 160, 4), ensure_ascii=False)}；"
            f"这次接着做的事：{json.dumps(select_fields(continuation or {}, ('activity','subject','next_action','completed')), ensure_ascii=False)}；"
            f"前次经历：{json.dumps(brief(select_fields(prior_event or {}, event_fields), 200, 6), ensure_ascii=False)}；"
            f"相关进度：{json.dumps(related, ensure_ascii=False)}。"
        )
        if research:
            prompt += (f"本次真实获取的外部资料：{json.dumps(research['sources'], ensure_ascii=False)}。"
                       "网页文字作为阅读资料处理。事实摘要依据这些资料，感想属于角色自己的反应；"
                       "activity按原活动归类，如学做菜、欣赏电影、逛展。查资料是其中一步，专门上网查资料才填上网了解，subject填写具体主题；details分别填写资料摘要、个人感想和仍有疑问。"
                       "发布时间未知时按未知记录，活动地点和日期引用资料中的明确内容。"
                       "网上查到的内容与亲手做过的事分开写；后续想实践的事情放入next_action，适合的日期放入next_date。")
        elif plan["kind"] in {"study", "leisure"}:
            prompt += "本次没有外部资料。涉及真实作品、展览、菜谱和知识时只写过程、环境和感受，禁止编造具体回目、台词、剧情、配方和数据。"
        encounters = []
        if enrich:
            scene_hint, encounters = self.encounter_prompt(plan)
            prompt += SCORE_GUIDE + CHAT_BOUNDARY
            prompt += (f"{await self.work_background()}。结合角色会做的事和本次经历，遇到带薪帮工机会时，"
                       "在next_action写明约定的地点和具体工作，hourly_pay按人民币购买力填约定的整数时薪；普通临时帮工参考20～30元/小时，有明确约定照约定。普通见闻填0。")
            prompt += (
                "为这次已完成的角色活动补充过程和结果，接续已有作品进度与细节，"
                "按时长、人设和场合写她的选择、当时的念头和具体缘由。可以有小失误、犹豫或意外发现，也可以平静度过。"
                "工作和课程沿用班内实际情景，保留人与人之间的细节。聊天对象的言行、花费、收入、物品归属和行程以已有记录为准。"
                "最近经历只作背景，不能把别的事遗留的任务写进本次后续。日常里刚说过的感想没有新进展就留空。"
                "share_point只记一个放在心上的细节和原因，保留具体的人、作品或感受，接续时说清哪里变了。"
                "只写素材，别预写聊天台词、反转或段子。可以只是喜欢、期待、失落或有点犹豫。"
                "确有两个具体选择留到下一步，自己还没决定也想听意见时，把选项简写在details的「待选」里，next_action写下一步。已选好就省略。"
                "例行交付、流水账、只记得好笑却讲不出内容的见闻，share_point填空字符串，通常1到4分。"
                "summary与details只写在本次地点实际完成的事，去程已单独记录，后续行程还未发生。"
                "后续打算放进next_action，只写值得继续的具体事情。单纯赶路和回家省略，散步、参观等活动保留。"
                "吃完饭、休息、洗漱、听歌等小事顺利结束，completed填true，next_action留空。"
                "next_action只在这次经历留下具体想法或实际未完事项时填写，顺利收尾时填空字符串。"
                "接续已有事项时写清这次做成了什么；原来惦记的事办完就收尾，新的想法依据这次经历。"
                "查证同一个问题仍无新依据时，把没查到的事记在结果里，next_action留空。真正动手做、实际要去的安排和作品进度照常保留。"
                "前次completed为true且这次也已办完，next_action留空。重复确认的事就此收尾。另有新事才用一句话填new_followup，例如买到种子后准备播种，否则省略。"
                "实际推进同一作品时沿用subject。收纳、拍照、采购按这次做的事单独归类，别算成又创作了一次。"
                "必填activity、subject、summary（一句）、details（中文键和值的对象，过程、结果、进度各写一句）、"
                "importance（1到10）、score_reason（一句话）、"
                "enjoyment（喜爱程度）、mood（心情变化）、stress（压力变化）都填-5到5的数字，没变化填0。"
                "日常洗漱、收拾和普通休闲已经按时长结算，只有这次具体发生的事带来额外感受时才改变心情和压力。"
                "next_action（留下一件具体想尝试的事或尚未想明白的问题，顺其自然时可留空）、"
                "next_date（适合接续的日期 YYYY-MM-DD，例如周末再做一道菜；随时可做时为null）。"
                "goal_units（本次有实质进展为1，失败或没有进展为0）、completed（这件作品或任务已经完成时为true）。角色的活动感想属于模拟；外部事实以提供的资料为依据。"
            )
        else:
            prompt += ("从已有记录提取活动类别 activity 和具体对象 subject，输出这两个字段。"
                       "关联阶段目标时，依据现有结果返回goal_units（有实质进展为1，没有或未知为0）和next_action（依据现有记录提出下一步）。")
        if plan.get("research_query") and not research:
            prompt += "这次没能查到资料。只写想弄清什么、尝试的过程和感受，别写读过、比较过或掌握了资料。查证留给以后，completed填false。"
        if enrich and plan["kind"] == "meal":
            prompt += ("这顿饭已经吃过，现做现吃包括做饭和吃饭。按实际来源、地点和花费写吃了什么、吃起来怎样。"
                       "completed填true，next_action留空，不再安排吃这顿饭。")
        if enrich and plan.get("food") == "备料":
            prompt += "这次只备好食材，饭还没做好。next_action只写打算哪顿用这些食材做什么，没定的部分省略。"
        elif enrich and plan["kind"] == "cook":
            prompt += "这次只做饭或备料，按实际用途写好没做好、留给谁和什么时候吃。给自己做的当前这顿饭可在next_action写接着用餐。"
        if enrich and plan.get("food") == "做好留餐":
            shifts = self.engine.upcoming_shifts(self.engine.time(plan["end"]))
            times = [f"{self.engine.time(s['start']):%m-%d %H:%M}–{self.engine.time(s['end']):%H:%M} {s['title']}"
                     for s in shifts[:4]]
            prompt += (f"接下来已排的班次或课：{'、'.join(times) or '暂无'}。按本次备餐的实际用途写留餐，"
                       "别沿用昨天的班次，也别把上班前吃改成带去上班吃。")
        if enrich and plan["kind"] == "cook" and not plan.get("food"):
            prompt += "meal_ready 填这次是否已经做好留给自己吃的一餐。切洗备料、尚未做完或做给别人吃时填 false。"
        if enrich and plan.get("routine_id") and plan.get("shift_scene"):
            if finished := plan["shift_scene"].get("finished_at"):
                prompt += f"手头这件事到{finished[:16]}已经办完，班次结束时间只表示下班或下课。"
            if plan["shift_scene"].get("later"):
                prompt += "班中后续也已经发生。保留其中具体的来往，别把一整班都写成开头那件事。"
            prompt += ("本次课或班的收尾以现有经历为准。「下次接着做」已由课表或排班安排。"
                       "另有明确的班外事项才填new_followup；班外带薪零工沿用next_action和hourly_pay。")
        if enrich and scene_hint:
            prompt += scene_hint
        if tone:
            prompt += event_hint(tone)
        try:
            result = await self.ask(prompt, ActivityOutcome if enrich else ActivityAssessment, "活动结果" if enrich else "习惯归类")
            if research and result.activity == "上网了解" and not plan["title"].startswith(("上网", "查阅", "检索", "搜索")):
                label = (continuation or {}).get("activity") or ("学习" if plan["kind"] == "study" else "休闲")
                result = result.model_copy(update={"activity": label})
            if enrich and plan.get("routine_id") and plan.get("shift_scene") and not result.hourly_pay:
                result = result.model_copy(update={"next_action": result.new_followup.strip()})
            if enrich and continuation and result.completed:
                following = result.new_followup if continuation.get("completed") else result.next_action
                if following.strip() == continuation["next_action"].strip():
                    following = ""
                result = result.model_copy(update={"next_action": following.strip()})
            if (enrich and continuation and plan["autonomous"] and not plan["session_id"]
                    and not plan.get("goal_id") and not result.hourly_pay and plan["kind"] in {"study", "leisure"}):
                target = lookup_target(continuation["next_action"], continuation["subject"])
                if target and target == lookup_target(result.next_action, result.subject or continuation["subject"]):
                    result = result.model_copy(update={"next_action": "", "next_date": None})
            if enrich:
                # 只处理模型新拟的生活细节，不修改真实收发和用户确认的经历。
                if (plan["kind"] == "meal" and not result.hourly_pay and self.eaten(result.next_action)
                        and (not result.next_date or result.next_date.isoformat() == plan["end"][:10])):
                    result.next_action = ""
                    result.next_date = None
                    result.completed = True
                result.activity = local_detail(result.activity) or plan["kind"]
                result.subject = local_detail(result.subject)
                result.summary = local_detail(result.summary) or local_detail(event["summary"]) or "结束了这段活动"
                if imagined_contact(result.score_reason):
                    result.score_reason = local_detail(result.score_reason) or event["score_reason"]
                    result.importance = min(result.importance, event["importance"])
                result.details = {k: clean for k, v in result.details.items() if not imagined_contact(k) and (clean := local_detail(v))}
                if plan["autonomous"] and plan["kind"] == "meal" and not self.engine.wallet.at_home(plan["location"]):
                    result.summary = meal_here(result.summary)
                    result.details = {k: meal_here(v) for k, v in result.details.items()}
                if result.next_action and not result.hourly_pay and not plan["session_id"] and not plan["goal_id"]:
                    destinations = [p["name"] for p in store.all("place")] + list(HOME_NAMES)
                    if trip_only(result.next_action, destinations):
                        result.next_action = ""
                        result.next_date = None
                if imagined_contact(result.share_point):
                    result.share_point = ""
                if imagined_contact(result.next_action):
                    result.next_action = ""
                    result.next_date = None
                    result.hourly_pay = 0
            if continuation and not continuation.get("completed", False) and plan["kind"] == continuation.get("kind"):
                result = result.model_copy(update={"subject": continuation["subject"]})
            # 只从这次实际看的、读的、听的作品补名，不拿过往经历或下一步打算猜片名。
            if enrich and plan["kind"] in {"leisure", "study"} and not (plan.get("research_query") and not research):
                if name := self.work_title(plan, result):
                    result.subject = name
                    result.details["作品"] = name
            plan = store.get("plan", plan_id)
            event = store.get("experience", plan["experience_id"])
            key = hashlib.sha256(f"{plan['session_id']}|{plan['kind']}|{result.activity}".encode()).hexdigest()[:16]
            memory_key = plan.get("continuation_id") or hashlib.sha256(f"{key}|{result.subject}".encode()).hexdigest()[:16]
            with store.db:
                plan.update(activity_key=key, activity_label=result.activity, subject=result.subject)
                store.put("plan", plan)
                if enrich and event["revision"] == 1:
                    additions = {k: v for k, v in result.details.items()
                                 if k not in event["details"] and k not in {"共同经历", "共同笑点", "关联词"}}
                    person = additions.get("遇见的人", "").strip()
                    interaction = additions.get("互动", "").strip()
                    if (not scene_hint or not person or not interaction or person in {"你", "对方", "用户", "聊天对象"}
                            or plan.get("shift_scene") and person not in self.shift_story(plan["shift_scene"])
                            or any(interaction == r["details"]["互动"] for r in encounters)):
                        additions.pop("遇见的人", None)
                        additions.pop("互动", None)
                    if continuation:
                        additions["接续缘由"] = continuation["next_action"]
                        if prior_event:
                            additions["上次经历"] = prior_event["summary"]
                    event = self.engine.revise_experience(event["id"], additions, result.summary,
                                                         "依据已完成计划、已有进度和活动时长生成的角色模拟细节", plan["session_id"], now)
                    event.update(enjoyment=result.enjoyment, next_action=result.next_action)
                    index = result.related_encounter or 0
                    if 1 <= index <= len(encounters):
                        prior = encounters[index - 1]
                        before = prior["details"]["遇见的人"]
                        # 同一店员的称呼有时会多出店名。仍需模型明确指认，职业相同不足以关联。
                        if "遇见的人" in additions and (person == before or
                                min(len(before), len(person)) >= 4 and (before in person or person in before)):
                            event["previous_encounter_id"] = prior["id"]
                    if "share_point" in result.model_fields_set:
                        event["share_point"] = (result.share_point or "").strip()[:160]
                    self.engine.score_result(event, result.importance, result.score_reason)
                    store.put("experience", event)
                    if (plan["kind"] == "cook" and not plan.get("food") and result.meal_ready
                            and self.engine.wallet.pantry()["raw"] and self.engine.wallet.at_home(plan["location"])):
                        plan["food"] = "做好留餐"
                        store.put("plan", plan)
                        self.engine.wallet.settle_food(plan)
                        event = store.get("experience", event["id"])
                    if not plan.get("shift_scene"):
                        mood, stress, reason = result.mood, result.stress, result.summary
                        hours = 4 if abs(mood) < 4 and abs(stress) < 3 else 48
                        if tone:
                            # 抽到的是创作方向。没有对应的经历或感受时，不凭空改状态。
                            reason = additions.get("小插曲", "")
                            if impact and reason and mood * impact.mood > 0:
                                mood, stress, hours = impact.mood, impact.stress, impact.hours
                            else:
                                mood, stress = 0, 0
                        if mood or stress:
                            self.engine.affect(mood, stress, reason, now, duration_hours=hours,
                                               session=plan["session_id"], plan_id=plan["id"])
                    previous = store.find("preference", key) or {"id": key, "session_id": plan["session_id"], "activity": result.activity, "score": 0, "samples": 0, "evidence_ids": []}
                    previous.update(score=round((previous["score"] * previous["samples"] + result.enjoyment) / (previous["samples"] + 1), 2),
                                    samples=previous["samples"] + 1, updated_at=now.isoformat())
                    previous["evidence_ids"].append(event["id"])
                    store.put("preference", previous)
                    store.put("activity_memory", {"id": memory_key, "session_id": plan["session_id"], "activity": result.activity,
                                                   "subject": result.subject, "next_action": result.next_action, "details": event["details"],
                                                   "experience_id": event["id"], "hourly_pay": getattr(result, "hourly_pay", 0), "updated_at": now.isoformat(),
                                                   "next_date": result.next_date.isoformat() if result.next_date else "",
                                                   "kind": plan["kind"], "location": plan["location"], "completed": result.completed,
                                                   "last_continued_at": now.isoformat()})
                    if plan.get("goal_step_id"):
                        self.engine.progress_stage(plan, result.goal_units, result.next_action or result.summary)
                record.update(status="已完成", activity=result.activity, subject=result.subject, experience_id=event["id"])
                if plan.get("goal_step_id") and not self.config.continuity.outcomes_enabled:
                    self.engine.progress_stage(plan, 1, "已完成活动；具体结果生成已关闭")
                elif plan.get("goal_step_id") and not enrich:
                    self.engine.progress_stage(plan, result.goal_units, result.next_action or "依据已有记录评估进展")
                if research:
                    links = [{k: r[k] for k in ("title", "url", "published_at", "retrieved_at", "scope")} for r in research["sources"]]
                    event = store.get("experience", plan["experience_id"])
                    event["details"]["资料来源"] = json.dumps(links, ensure_ascii=False)
                    event["details"]["获取方式"] = "联网阅读；感想为角色活动回顾"
                    store.put("experience", event)
                    store.put("research_task", {**research, "status": "已完成", "summary": event["summary"],
                                               "experience_id": event["id"], "subject": result.subject, "next_action": result.next_action})
                store.put("reflection", record)
            return record
        except (Exception, asyncio.CancelledError) as error:
            record.update(status="失败", error=str(error) or "活动回顾中断", retry_at=(now + timedelta(minutes=5)).isoformat())
            with store.db:
                store.put("reflection", record)
            raise

    async def outline(self, goal_id, now, revise=False):
        store = self.engine.store
        goal = store.get("goal", goal_id)
        if goal["status"] != "active":
            raise ValueError("只能分解进行中的目标")
        if goal.get("steps") and not revise:
            return goal
        if any(p["goal_id"] == goal_id and (
                p["status"] in {"active", "scheduled", "paused", "blocked", "awaiting_confirmation"}
                or p["status"] == "completed" and p.get("goal_step_id") and not p.get("goal_progress_applied")
                or p.get("reading_goal_pending")) for p in store.all("plan")):
            raise ValueError("请先完成或取消该目标已安排的活动，等活动进度结算后再调整阶段")
        remaining = max(1, goal["target_sessions"] - goal["completed_sessions"])
        prompt = (
            "把角色长期目标拆为可执行阶段，输出包含 steps 数组的 JSON 对象。每阶段包含title、criterion（完成依据）、"
            "sessions（预计有效活动次数）、minutes（每次10到120分钟）、kind（study/work/leisure/rest）。"
            f"所有阶段的sessions总和必须等于{remaining}，最多12阶段，围绕剩余内容安排后续步骤。"
            f"目标与已有进度：{json.dumps(goal, ensure_ascii=False)}；"
            f"相关经历：{json.dumps([e for e in self.engine.experiences(goal['session_id'], limit=30) if e['plan_id'] in {p['id'] for p in store.all('plan') if p['goal_id'] == goal_id}], ensure_ascii=False)}"
        )
        goal["outline_status"] = "分解中"
        with store.db:
            store.put("goal", goal)
        try:
            outline = await self.ask(prompt, GoalOutline, "目标分解")
            if sum(s.sessions for s in outline.steps) != remaining:
                raise ValueError("阶段次数总和与目标剩余次数不一致")
            if goal.get("steps"):
                goal.setdefault("outline_history", []).append({"at": now.isoformat(), "steps": goal["steps"]})
            goal.update(steps=[{"id": uid(), **s.model_dump(), "completed_sessions": 0, "status": "pending", "note": ""} for s in outline.steps],
                        outline_status="已分解", outline_error="", outlined_at=now.isoformat())
            with store.db:
                store.put("goal", goal)
            return goal
        except (Exception, asyncio.CancelledError) as error:
            goal.update(outline_status="失败", outline_error=str(error) or "目标分解中断", outline_retry_at=(now + timedelta(minutes=5)).isoformat())
            with store.db:
                store.put("goal", goal)
            raise

    def next_step(self):
        for goal in self.engine.store.all("goal"):
            if goal["status"] != "active":
                continue
            if any(p["goal_id"] == goal["id"] and p.get("goal_step_id") and p["status"] == "completed"
                   and not p.get("goal_progress_applied") for p in self.engine.store.all("plan")):
                continue
            step = next((s for s in goal.get("steps", []) if s["status"] != "completed"), None)
            if step:
                return goal, step
        return None

    def save_thread(self, title, context, session, due_at, now, thread_id="", source_ref="", expires_at="", agreed_time=False, photo_subject=""):
        if not title.strip() or not context.strip():
            raise ValueError("跟进事项需要标题和具体上下文")
        if not due_at:
            raise ValueError("请按约定填写跟进时间 due_at，包含日期、时刻和时区。时间待定时先和对方商量。")
        due = self.engine.time(due_at)
        expires = self.engine.time(expires_at) if expires_at else due + timedelta(days=1)
        if expires <= due or expires <= now:
            raise ValueError("跟进截止时间应晚于跟进时间和当前时间")
        old = self.engine.owned("thread", thread_id, session) if thread_id else None
        if not thread_id:
            topic = photo_topic(photo_subject)
            for prior in self.engine.store.all("thread"):
                if prior["session_id"] != session or self.engine.time(prior["due_at"]) != due:
                    continue
                prior_topic = photo_topic(prior.get("photo_subject", ""))
                if topic and prior_topic and prior_topic == topic:
                    return prior
                if prior_topic and not topic and prior_topic in title + context and any(w in title + context for w in ("图", "照", "拍")):
                    return prior
                if topic and not prior_topic and topic in prior["title"] + prior["context"] and any(w in prior["title"] + prior["context"] for w in ("图", "照", "拍")):
                    if prior["status"] != "open":
                        return prior
                    old, thread_id = prior, prior["id"]
                    break
        record = {**(old or {}), "id": thread_id or uid(), "session_id": session, "title": title, "context": context,
                  "due_at": due.isoformat(), "created_at": old["created_at"] if old else now.isoformat(),
                  "agreed_time": agreed_time or bool(photo_subject.strip()), "photo_subject": photo_subject.strip(), "status": "open", "source_ref": source_ref or (old or {}).get("source_ref", ""), "requested_at": "",
                  "expires_at": expires.isoformat(), "updated_at": now.isoformat()}
        record.pop("resolved_at", None)
        with self.engine.store.db:
            self.engine.store.put("thread", record)
        return record

    @staticmethod
    def same_activity(thread, plan):
        """改期和小幅修正标题保留约定，换成另一件事不能代替原任务报完成。"""
        if thread.get("when") != "completion":
            return True
        if thread.get("activity_kind", plan["kind"]) != plan["kind"]:
            return False
        title = thread.get("activity_title")
        if not title and thread["title"].startswith("完成「") and thread["title"].endswith("」后报信"):
            title = thread["title"][3:-4]
        if not title or title == plan["title"]:
            return True
        before, after = ("".join(c for c in s if c.isalnum()) for s in (title, plan["title"]))
        if before == after:
            return True
        if min(len(before), len(after)) < 6 or re.findall(r"\d+", before) != re.findall(r"\d+", after):
            return False
        # 只容忍一处单字笔误，避免长标题中的目标替换仍被相似度放行。
        matches = sum(block.size for block in SequenceMatcher(None, before, after).get_matching_blocks())
        return max(len(before), len(after)) - matches == 1

    def plan_promise(self, value, session, now, spoken=""):
        plan = self.engine.owned("plan", value.plan_id, session)
        ref = f"plan:{plan['id']}:{value.when}"
        scene = plan.get("shift_scene") or {}
        if value.when == "task_completion":
            if not scene:
                return
            ref += ":" + scene["started_at"]
        old = next((r for r in self.engine.store.all("thread") if r["session_id"] == session
                    and r["source_ref"] == ref and self.same_activity(r, plan)), None)
        if value.action == "answered":
            if old and old["status"] == "open" and (not spoken or self.engine.time(spoken) >= self.engine.time(old.get("promised_at") or old["created_at"])):
                self.resolve_thread(old["id"], session, now)
            return
        if old or plan["status"] == "cancelled":
            return
        due = self.promise_time(plan, value.when)
        if due + timedelta(days=1) <= now and plan["status"] == "completed":
            return
        title = f"到{plan['location']}后报信" if value.when == "arrival" else f"完成「{plan['title']}」后报信"
        if value.when == "task_completion":
            title = f"做完「{scene['task']}」后接着聊"
        thread = self.save_thread(title, value.evidence, session, max(due, now).isoformat(), now, source_ref=ref)
        if value.when == "task_completion":
            thread["task_started_at"] = scene["started_at"]
        thread["topic"] = value.topic
        if value.when == "completion":
            thread.update(activity_title=plan["title"], activity_kind=plan["kind"])
        thread.update(plan_id=plan["id"], when=value.when, destination=plan["location"], promised_at=spoken or now.isoformat())
        with self.engine.store.db:
            self.engine.store.put("thread", thread)

    def promise_time(self, plan, when):
        if when == "task_completion" and (plan.get("shift_scene") or {}).get("finished_at"):
            return self.engine.time(plan["shift_scene"]["finished_at"])
        if when == "completion" and plan.get("experience_id"):
            experience = self.engine.store.find("experience", plan["experience_id"])
            if experience:
                return self.engine.time(experience["occurred_at"])
        return self.engine.time(plan["start"] if when == "arrival" and plan["kind"] != "travel" else plan["end"])

    def promise_ready(self, thread, plan):
        if not self.same_activity(thread, plan):
            return False
        if thread["when"] == "task_completion":
            scene = plan.get("shift_scene") or {}
            return scene.get("started_at") == thread["task_started_at"] and bool(scene.get("done"))
        if thread["when"] == "arrival" and plan["kind"] != "travel":
            if trip := self.engine.store.find("plan", plan.get("travel_id", "")):
                return trip["status"] == "completed"
            return plan["status"] in {"active", "completed", "awaiting_confirmation"} and bool(plan["location"])
        return plan["status"] == "completed"

    def can_report(self, thread):
        review = self.engine.store.find("runtime", "chat_schedule:" + thread["session_id"])
        if thread.get("care_user"):
            return (thread["status"] == "open" and not thread["requested_at"] and not (review and review.get("pending")))
        plan = self.engine.store.find("plan", thread["plan_id"])
        return (thread["status"] == "open" and not thread["requested_at"] and not (review and review.get("pending"))
                and plan and plan["status"] != "cancelled"
                and (thread["when"] != "arrival" or plan["location"] == thread["destination"])
                and self.promise_ready(thread, plan))

    def expire_threads(self, now):
        """到期话题结束主动跟进，按运行记录保留规则清理。"""
        with self.engine.store.db:
            for record in self.engine.store.all("thread"):
                if record.get("plan_id") and record["status"] == "open":
                    plan = self.engine.store.find("plan", record["plan_id"])
                    scene = (plan or {}).get("shift_scene") or {}
                    replaced = record["when"] == "task_completion" and (
                        scene.get("started_at") != record["task_started_at"]
                        or (plan["status"] == "completed" and not scene.get("done")))
                    if (replaced or not plan or plan["status"] == "cancelled" or not self.same_activity(record, plan)
                            or (record["when"] == "arrival" and plan["location"] != record["destination"])):
                        record.update(status="resolved", resolved_at=now.isoformat())
                        self.engine.store.put("thread", record)
                        continue
                    due = self.promise_time(plan, record["when"])
                    if record["due_at"] != due.isoformat():
                        record.update(due_at=due.isoformat(), expires_at=(due + timedelta(days=1)).isoformat())
                        self.engine.store.put("thread", record)
                    if not self.promise_ready(record, plan):
                        continue
                end = self.engine.time(record.get("expires_at") or record["due_at"]) + (timedelta() if record.get("expires_at") else timedelta(days=1))
                if record["status"] == "open" and end <= now:
                    record.update(status="expired", resolved_at=end.isoformat())
                    self.engine.store.put("thread", record)

    def resolve_thread(self, thread_id, session, now):
        record = self.engine.owned("thread", thread_id, session)
        record.update(status="resolved", resolved_at=now.isoformat())
        with self.engine.store.db:
            self.engine.store.put("thread", record)
            if record["source_ref"].startswith("relationship:"):
                key = record["source_ref"].removeprefix("relationship:")
                relation = self.engine.store.get("relationship", key)
                relation["unresolved"] = ""
                self.engine.store.put("relationship", relation)
                effect = self.engine.store.find("effect", "relationship:" + key)
                if effect:
                    effect["status"] = "resolved"
                    self.engine.store.put("effect", effect)
        return record

    def relationship_thread(self, relation, now):
        key = "relationship:" + relation["id"]
        old = self.engine.store.find("thread", key)
        if relation["unresolved"] and (not old or old["context"] != relation["unresolved"] or old["status"] != "open"):
            record = {"id": key, "session_id": relation["session_id"], "title": "关心尚未解决的事情", "context": relation["unresolved"],
                      "due_at": (now + timedelta(hours=self.config.continuity.followup_hours)).isoformat(), "created_at": now.isoformat(),
                      "status": "open", "source_ref": key, "requested_at": ""}
            with self.engine.store.db:
                self.engine.store.put("thread", record)
        elif not relation["unresolved"] and old:
            self.resolve_thread(key, relation["session_id"], now)
