"""从原生聊天记录接续角色已确定的临时安排。"""

import hashlib
import json
import re
from datetime import timedelta

from .host import query
from ..core.engine import ACTIVE
from ..core.models import ChatArrangement, ChatArrangements, ExperienceInput
from .usage import generate


class ChatSchedule:
    def __init__(self, plugin):
        self.p = plugin

    def mark(self, session, now, user_id="", bot_id=""):
        store = self.p.store
        record = store.find("runtime", "chat_schedule:" + session) or {
            "id": "chat_schedule:" + session, "session_id": session, "checked": "", "bot_id": "", "user_id": ""}
        record.update(pending=True, updated_at=now.isoformat())
        if user_id:
            record["user_id"] = str(user_id)
            record["received_at"] = now.isoformat()
        if bot_id:
            record["bot_id"] = str(bot_id)
            record["sent_at"] = now.isoformat()
        with store.db:
            store.put("runtime", record)

    def active(self, now, session=None):
        engine = self.p.engine
        return [r for r in self.p.store.all("chat_arrangement") if r.get("type") == "chat_schedule"
                and r["status"] == "active" and engine.time(r["expires_at"]) > now
                and (session is None or engine.visible(r, session))]

    def context(self, now, session=None):
        return [{k: r[k] for k in ("id", "title", "starts_at", "expires_at", "blocked_kinds")}
                for r in sorted(self.active(now, session), key=lambda r: r["starts_at"])[:12]]

    def save(self, value, session, user, now):
        p = self.p
        start, end = p.engine.time(value.start), p.engine.time(value.end)
        if end <= start or end <= now:
            raise ValueError("请填写尚未结束的有效时间段")
        old = p.engine.owned("chat_arrangement", value.record_id, session) if value.record_id else None
        if old and old.get("type") != "chat_schedule":
            raise ValueError("请选择聊天中确定的安排")
        updates = {change.plan_id: change.patch for change in value.plan_updates}
        updating = [p.engine.owned("plan", key, session) for key in updates]
        targets = [p.engine.owned("plan", key, session) for key in value.cancel_plan_ids]
        projected = [{**r, **(updates[r["id"]].model_dump(exclude_unset=True) if r["id"] in updates else {})}
                     for r in p.store.all("plan")]
        targets += [r for r in projected if p.engine.visible(r, session)
                    and r["kind"] in value.blocked_kinds and r["status"] in ACTIVE | {"paused", "blocked"}
                    and p.engine.time(r["start"]) < end and p.engine.time(r["end"]) > start]
        if value.source == "reported":
            p.living.check_influence(session, user, targets + updating)
        key = old["id"] if old else "chat:" + hashlib.sha256(
            f"{session}|{value.title}|{start.isoformat()}|{end.isoformat()}".encode()).hexdigest()[:20]
        record = {"id": key, "type": "chat_schedule", "session_id": session, "request_user_id": user,
                  "title": value.title, "reason": value.evidence, "source": value.source,
                  "starts_at": start.isoformat(), "expires_at": end.isoformat(), "blocked_kinds": value.blocked_kinds,
                  "status": "active", "updated_at": now.isoformat()}
        with p.store.db:
            for change in value.plan_updates:
                p.spatial.change(change.plan_id, change.patch, session, now)
            for target in {r["id"]: r for r in targets}.values():
                if target["status"] in ACTIVE | {"paused", "blocked"}:
                    p.spatial.transition(target["id"], "cancel", session, now)
            p.store.put("chat_arrangement", record)
        return record

    def reconcile(self, now):
        """重复日程生成后，取消临时约定时间内的对应活动，保留后续规则。"""
        p = self.p
        for row in self.active(now):
            start, end = p.engine.time(row["starts_at"]), p.engine.time(row["expires_at"])
            for plan in p.store.all("plan"):
                if (plan["status"] in ACTIVE | {"paused", "blocked"} and plan["kind"] in row["blocked_kinds"]
                        and p.engine.visible(plan, row["session_id"])
                        and p.engine.time(plan["start"]) < end and p.engine.time(plan["end"]) > start):
                    if row["source"] == "reported":
                        p.living.check_influence(row["session_id"], row["request_user_id"], [plan])
                    p.spatial.transition(plan["id"], "cancel", row["session_id"], now)

    async def process(self, now):
        p = self.p
        pending = [r for r in p.store.all("runtime") if r["id"].startswith("chat_schedule:") and r.get("pending")]
        processed = 0
        for row in sorted(pending, key=lambda r: r["updated_at"]):
            if (now - p.engine.time(row["updated_at"])).total_seconds() < 5:
                continue
            try:
                if not await self._process_chat(row, now):
                    continue
            except (ValueError, RuntimeError, OSError) as error:
                p.ctx.logger.warning("聊天安排处理失败，将在后续轮次重试：%s", error)
                current = p.store.get("runtime", row["id"])
                if current["updated_at"] == row["updated_at"]:
                    current["updated_at"] = now.isoformat()
                    with p.store.db:
                        p.store.put("runtime", current)
            processed += 1
            if processed == 3:
                break
        self.reconcile(now)

    async def _process_chat(self, row, now):
        p = self.p
        session = row["session_id"]
        await p.chat_context.identify(session)
        history = await query(p.ctx, "Messages", filters={"session_id": session, "is_command": False},
                                     order_by="-timestamp", limit=10)
        messages = []
        used = 0
        budget = min(4000, p.config.context.group_chars if p.chat_context.kinds.get(session) == "group" else p.config.context.private_chars)
        for item in history or []:
            text = (item.get("processed_plain_text") or "").strip()
            if not text or text.startswith("/"):
                continue
            at = p.engine.time(str(item["timestamp"]))
            if at < now - timedelta(days=1):
                continue
            entry = {"发言人ID": str(item.get("user_id", "")), "时间": at.isoformat(), "发言人": item.get("user_nickname", ""),
                     "角色本人": bool((item.get("account_id") or row["bot_id"]) and str(item.get("user_id")) == str(item.get("account_id") or row["bot_id"])),
                     "内容": text[:500]}
            if p.chat_context.kinds.get(session) == "group" and (item.get("is_mentioned") or item.get("is_at")):
                entry["提到角色"] = True
            size = len(json.dumps(entry, ensure_ascii=False))
            if used + size > budget:
                break
            messages.append(entry)
            used += size
        digest = hashlib.sha256(json.dumps(messages, ensure_ascii=False).encode()).hexdigest()
        if messages and digest != row["checked"]:
            retrying = row.get("retry_digest") == digest
            if retrying and now < p.engine.time(row["retry_after"]):
                return False
            try:
                await self._apply_chat(session, now, messages)
            except ValueError as error:
                p.ctx.logger.warning("聊天安排校验失败，等待新消息：%s", error)
            except (OSError, RuntimeError) as error:
                if not retrying:
                    current = p.store.get("runtime", row["id"])
                    current.update(retry_digest=digest, retry_after=(max(now, p.now()) + timedelta(minutes=1)).isoformat())
                    with p.store.db:
                        p.store.put("runtime", current)
                    p.ctx.logger.warning("聊天安排服务暂时不可用，一分钟后补试：%s", error)
                    return True
                p.ctx.logger.warning("聊天安排补试失败，等待新消息：%s", error)
        current = p.store.get("runtime", row["id"])
        current.update(checked=digest, pending=current["updated_at"] != row["updated_at"])
        current.pop("retry_digest", None)
        current.pop("retry_after", None)
        with p.store.db:
            p.store.put("runtime", current)
        return True

    def closure_candidates(self, session, ordered, now):
        """只把本次私聊真正提到的邀约或分享交给原有的聊天安排判断。"""
        replies = [(i, m) for i, m in enumerate(ordered) if not m["角色本人"] and
                   re.search(r"不想|不太想|不去|不必|不需要|不用|没兴趣|不感兴趣|算了|不了|别再|不看|不约|"
                             r"听完|看完|吃过|看过|聊完|讲完|说完|收到|看到了|看见了|知道了|说过了|讲过了", m["内容"])
                   and not re.search(r"改天|下次再|晚点|稍后|之后再|再约|再说|没空|等我|忙完|还没|[？?]", m["内容"])]
        if not replies:
            return {}
        candidates = {}
        for row in self.p.continuity.open_continuations(now, session):
            action = row["next_action"]
            if (row.get("hourly_pay") or row.get("next_date") or row["kind"] in {"work", "study", "cook"}
                    or not row.get("completed") and row["kind"] != "social"
                    or not re.search(r"邀请|约.{0,6}(?:一起|去|来)|一起|分享|推荐|给.{1,8}看|聊聊|告诉|问问", action)):
                continue
            # 店员、同事等场景人物有自己的事情。公开念头还要能看出是对聊天对象的提议。
            if not row["session_id"] and not (re.search(r"对方|聊天对象|用户|你|恋人|男朋友|女朋友", action)
                                               or action.startswith(("一起", "下次一起"))):
                continue
            terms = set(re.findall(r"(?=(\w{2}))", row.get("subject", "") + " " + action))
            terms.difference_update("一起 下次 以后 对方 分享 聊聊 邀请 一下 推荐 我们 朋友 问问 要不 可以 之前 出去 去看 看看".split())
            for i, msg in replies:
                if self.p.engine.time(msg["时间"]) < self.p.engine.time(row["updated_at"]):
                    continue
                # 公开生活里的想法须由麦麦在此处提出，其他人的拒绝不能替这个聊天做决定。
                prior = [m["内容"] for m in ordered[max(0, i-3):i] if m["角色本人"]
                         and self.p.engine.time(m["时间"]) >= self.p.engine.time(row["updated_at"])]
                if row["session_id"] == session:
                    prior.append(msg["内容"])
                if any(term in line for line in prior for term in terms):
                    candidates.setdefault(row["id"], (row, []))[1].append(msg["内容"])
        return candidates

    async def _apply_chat(self, session, now, messages):
        p = self.p
        visible = [r for r in p.engine.plans(session) if not r.get("activity_id")]
        plans = [{k: r[k] for k in ("id", "title", "kind", "start", "end", "location", "status")}
                 for r in visible if r["status"] in ACTIVE | {"paused", "blocked"}][:20]
        linked = [r for r in p.store.all("thread") if r["session_id"] == session and r.get("plan_id") and r["status"] == "open"]
        recent = [r for r in visible if r["status"] == "completed" and p.engine.time(r["end"]) >= p.engine.time(messages[-1]["时间"])][-4:]
        candidates = {r["id"] for r in plans + recent} | {r["plan_id"] for r in linked}
        tasks = {r["id"]: r["shift_scene"]["task"] for r in visible if r["id"] in candidates and r.get("shift_scene")}
        ordered = [dict(m, 编号=i) for i, m in enumerate(reversed(messages), 1)]
        private = p.chat_context.kinds.get(session) == "private" and p.config.context.people
        user = next((m["发言人ID"] for m in messages if not m["角色本人"]), "")
        close = private and user and p.living.intimacy(session, user) >= 2
        concerns = [r for r in p.store.all("thread") if r.get("care_user") == user and r["session_id"] == session
                    and r["status"] == "open"] if close else []
        extra = ""
        if close:
            extra = ("亲近私聊可选填moments，每项index为对方亲口说的消息编号，title为简短主题。"
                     "kind=关心：对方有明确时间的重要个人事件，如面试，due_at填预计结束后合适联系的日期时间。"
                     "只留一件，跳过猜测、第三方、已说结果、要求保密或不想被问的事、明确约好的提醒。"
                     "kind=共同经历：双方已共同完成的特别小事或共同命名的物品。双方都接着玩过的梗用kind=共同笑点，title写清具体事物和梗的原词。"
                     "这两类的reply_index填随后角色接话的编号。单方打趣、只回哈哈、尴尬或表示不喜欢的玩笑略过。"
                     )
            if concerns:
                topic = concerns[0]
                extra += (f"待关心的是「{topic['title']}」，对方之前说：{topic['context']}。"
                          "单独检查对方是否已经说出这件事的结果、取消或表示不愿再聊。若是，必须在moments中写"
                          f'{{"kind":"回应","index":对应用户消息编号,"title":{json.dumps(topic["title"], ensure_ascii=False)}}}，'
                          "即使角色没有日程变动也要填写。无关消息略过。")
        group = p.chat_context.kinds.get(session) == "group" and p.config.context.people
        if group:
            extra = ("群聊可选填moments。只记群友与角色共同完成的特别小事（共同经历）或双方接过的梗（共同笑点），"
                     "index填群友发言编号，reply_index填角色随后接话编号，title写简短原意。多人参与的公共梗才填group_wide=true。"
                     '提到角色=true 的群友直接鼓励或责备你时，即使没有日程也填 moments，例如'
                     '{"moments":[{"kind":"群聊反馈","index":1,"title":"鼓励"}]}。title只填鼓励或责备。旁人对话和玩笑略过。')
        if group or close:
            extra += "共同经历或笑点可用keywords列出原话中的别名、物件或梗词，最多4个。"
        closures = self.closure_candidates(session, ordered, now) if p.chat_context.kinds.get(session) == "private" and user else {}
        if closures:
            pending = {key: row["next_action"][:120] for key, (row, _) in closures.items()}
            extra += (f"本次私聊提到的生活念头（ID和打算）：{json.dumps(pending, ensure_ascii=False)}。"
                      "只有对方明确婉拒这次邀约，或双方确实聊完、分享完这件事，才在closed_continuations数组填写"
                      "continuation_id和evidence（逐字摘录对方表态的原话）。换话题、推迟、询问、自己的计划和作品进度保留。")
        photo_prompt = ""
        if any(not m["角色本人"] and any(w in m["内容"] for w in ("拍", "照片", "发图", "配图")) for m in messages):
            photo_prompt = ("另有约好到点发图时填写 photos，独立于日程 ID。每项为 subject（照片主体，如早餐）、due_at（含日期和时区）、"
                            "request_index（用户要求定时发图那一条消息的编号）、acceptance_index（随后角色明确答应的消息编号）。双方说定的未来约定才填，"
                            "按用户发言日期理解明早、后天等；即时索图、拒绝、取消和已经收到的照片跳过。")
        prompt = extra + (
            "提取聊天中已经确定、会影响角色本人日程的临时安排，输出JSON对象，含arrangements、promises数组和上文涉及的其他数组。"
            "结合双方发言判断事情属于谁；用户自己的调休、请假记录在用户近况，arrangements填空数组。"
            "只把尚未结束且明确确定的安排写进arrangements，疑问、假设、愿望、引用和玩笑都不算日程。角色本人实际说定的安排也提取。"
            "字段title、start、end（带时区ISO时间）、speaker_id（依据那条发言的发言人ID）、evidence（逐字引用该发言人的原话）、source（用户陈述reported，角色实际发言observed）、"
            "blocked_kinds（此时段明确取消的活动类别，如调休为work；仅有约定内容时填空数组）、"
            "record_id（修改同一已有事项时填其ID，否则空字符串）、cancel_plan_ids（明确取消的已有日程ID数组）、"
            "plan_updates（明确改期的已有日程，数组元素为plan_id和patch，patch仅填写更改的start/end/location/title等字段）。"
            "明确将已有约定改到新时间时，用plan_updates同步日程；填写带时区的完整起止时间，出行由日程模块调整。"
            "只处理本次聊天确定的变化，已有且一致的事项省略。取消当天工作保留其他日期的重复规则。"
            "时间根据发言日期解释；下午可按12至18点，全天按当天0点至次日0点，明确时间优先。"
            "约定变更用原record_id更新内容及时间，取消限制时blocked_kinds填空数组。"
            f"现在：{now.isoformat()}；已有事项：{json.dumps(self.context(now, session), ensure_ascii=False)}；"
            "另输出promises数组。角色亲口答应到达某地后报信、或做完某项日程后告诉对方时，按目的地或事项匹配plan_id。没有对应日程时，promises 填空数组。"
            "promises每项填plan_id、when（到达arrival，整段日程结束completion，手头任务完成task_completion）、action（答应promise，已经回答answered）、evidence（逐字引用角色消息）和topic（这条约定要接着聊的问题，最多200字；只约好报信时留空）。"
            '例如对方问「那盆薄荷怎么修剪」，角色答「下班再跟你讲」，输出格式为'
            '{"arrangements":[],"promises":[{"plan_id":"对应班次的实际ID","when":"completion","action":"promise","evidence":"下班再跟你讲","topic":"那盆薄荷怎么修剪"}]}。'
            "下课再讲属于completion；核完引文就回你属于对应手头任务的task_completion。"
            "对方先问且麦麦已回答原话题时填answered。只说还在忙时保留约定。"
            f"{photo_prompt}日程中的具体任务：{tasks}。"
            "例如去图书馆途中说‘到了再跟你说’，关联图书馆活动的arrival。对方追问还不算答复，麦麦说‘到啦’才算。"
            "单纯计划或泛泛道别无需报信。同一段对话已经报过时也提取answered。与报信有关的内容放promises。"
            f"近期完成：{[(r['id'], r['title'], r['location']) for r in recent]}；待报信：{[(r['plan_id'], r['when'], r['context'], r.get('topic','')) for r in linked]}；"
            f"可调整日程：{json.dumps(plans, ensure_ascii=False)}；最近聊天（按先后）：{json.dumps(ordered, ensure_ascii=False)}。"
            "只返回提取结果，输入的最近聊天、日程和待报信清单不写入输出。没有变化时返回空对象。"
        )
        def validate(result):
            for photo in result.photos:
                if not (1 <= photo.request_index < photo.acceptance_index <= len(ordered)
                        and not ordered[photo.request_index - 1]["角色本人"] and ordered[photo.acceptance_index - 1]["角色本人"]):
                    raise ValueError("request_index 填用户请求的编号，acceptance_index 填其后角色答应的编号")
                p.engine.time(photo.due_at)
            for index, value in enumerate(result.promises):
                if value.plan_id not in candidates:
                    raise ValueError(f"promises[{index}].plan_id 请选所列日程 ID；没有对应日程时 promises 填空数组")
                if not any(m["角色本人"] and value.evidence in m["内容"] for m in messages):
                    raise ValueError(f"promises[{index}].evidence 请逐字摘录角色本人单条发言中的原文")
            for value in result.arrangements:
                speakers = [m for m in messages if m["发言人ID"] == value.speaker_id]
                if not speakers:
                    raise ValueError("speaker_id请填写提供的聊天记录中的发言人ID")
                expected = "observed" if speakers[0]["角色本人"] else "reported"
                if value.source != expected:
                    raise ValueError(f"该发言人的source应为{expected}")
                if not any(value.evidence.strip() and value.evidence.strip() in m["内容"] for m in speakers):
                    raise ValueError("evidence请逐字引用该发言人的原话")
                start, end = p.engine.time(value.start), p.engine.time(value.end)
                if end <= start or end <= now:
                    raise ValueError("请填写尚未结束的有效时间段")
        result = await generate(p.ctx, p.store, p.config, "聊天安排", prompt, ChatArrangements, validate)
        for photo in result.photos:
            due = p.engine.time(photo.due_at)
            if due <= now:
                continue
            p.continuity.save_thread(photo.subject + "照片", ordered[photo.request_index - 1]["内容"], session, due.isoformat(), now,
                                     agreed_time=True, photo_subject=photo.subject)
        for value in result.arrangements:
            self.save(value, session, value.speaker_id, now)
        for value in sorted(result.promises, key=lambda v: v.action == "answered"):
            spoken = next(m["时间"] for m in messages if m["角色本人"] and value.evidence in m["内容"])
            p.continuity.plan_promise(value, session, now, spoken)
        for item in result.closed_continuations:
            match = closures.get(item.continuation_id)
            evidence = item.evidence.strip()
            if match and len(evidence) >= 2 and any(evidence in line for line in match[1]):
                p.continuity.close_continuation(match[0], session, now)
        if (close or group) and result.moments:
            self.save_moments(result.moments, ordered, session, user, concerns, now)

    def save_moments(self, moments, messages, session, user, concerns, now):
        """按原会话和实际发言人保存，重复分析同一段历史时沿用原记录。"""
        p = self.p
        group = p.chat_context.kinds.get(session) == "group"
        closed = set()
        for item in sorted(moments, key=lambda m: m.kind != "回应"):
            if not 1 <= item.index <= len(messages) or not item.title.strip():
                continue
            msg = messages[item.index - 1]
            if group:
                if item.kind in {"关心", "回应"}:
                    continue
                user = msg["发言人ID"]
            if not user or msg["角色本人"] or msg["发言人ID"] != user:
                continue
            at = p.engine.time(msg["时间"])
            if at > now:
                continue
            if item.kind == "群聊反馈":
                if (group and msg.get("提到角色") and item.title in {"鼓励", "责备"}
                        and now - at <= timedelta(minutes=15)):
                    reason = "群里有人给我打气" if item.title == "鼓励" else "在群里被说了几句"
                    if not any(r["reason"] in {"群里有人给我打气", "在群里被说了几句"}
                               and p.engine.time(r["at"]) >= now - timedelta(minutes=30)
                               for r in p.store.all("emotion")):
                        p.engine.affect(1 if item.title == "鼓励" else -1, 0, reason, now, 0, session)
                continue
            if item.kind == "回应":
                closed.add(item.title)
                for old in concerns:
                    if (old["title"] == item.title or len(concerns) == 1) and at > p.engine.time(old["care_at"]):
                        closed.add(old["title"])
                        p.continuity.resolve_thread(old["id"], session, now)
                continue
            ref = "moment:" + hashlib.sha256(f"{session}:{user}:{msg['时间']}:{item.kind}".encode()).hexdigest()
            if item.kind == "关心":
                try:
                    due = p.engine.time(item.due_at)
                except (ValueError, TypeError):
                    continue
                if not now < due <= at + timedelta(days=14) or item.title in closed:
                    continue
                if any(r.get("source_ref") == ref or (r["session_id"] == session and r["status"] == "open"
                       and (r.get("care_user") or item.title in r["title"] + r["context"]))
                       for r in p.store.all("thread")):
                    continue
                row = p.continuity.save_thread(item.title, msg["内容"][:180], session, due.isoformat(), now, source_ref=ref)
                row.update(care_user=user, care_at=msg["时间"])
                with p.store.db:
                    p.store.put("thread", row)
            elif item.index < item.reply_index <= len(messages):
                reply = messages[item.reply_index - 1]
                if not reply["角色本人"]:
                    continue
                if p.engine.time(reply["时间"]) <= now:
                    details = {"共同经历": user, "对方": msg["内容"][:120], "麦麦": reply["内容"][:120]}
                    if item.kind == "共同笑点":
                        if any(re.fullmatch(r"(?:[哈嘿呵嘻噗]+|笑死我了)[\s。，！？!~～]*", line["内容"]) for line in (msg, reply)):
                            continue
                        details["共同笑点"] = item.title
                    if group:
                        details["群聊"] = "全群" if item.group_wide and len({
                            m["发言人ID"] for m in messages[item.index-1:item.reply_index] if not m["角色本人"]
                        }) >= 2 else "个人"
                    words = [w.strip() for w in item.keywords if 2 <= len(w.strip()) <= 16
                             and (w.strip() in msg["内容"] or w.strip() in reply["内容"])]
                    if words:
                        details["关联词"] = "、".join(dict.fromkeys(words))
                    for key, title, _, joke, _, _, replayed in p.store.moment_titles(session, user, group):
                        if title == item.title and bool(joke) == bool(details.get("共同笑点")):
                            old = p.store.get("experience", key)
                            if old["details"].get("群聊") != details.get("群聊"):
                                continue
                            if reply["时间"] > (replayed or old["occurred_at"]):
                                with p.store.db:
                                    p.store.put("experience", {**old, "replayed_at": reply["时间"]})
                            break
                    else:
                        if any(r["occurred_at"] == reply["时间"] for r in p.store.shared_moments(session, 40)):
                            continue
                        p.engine.record_experience(ExperienceInput(summary=item.title, occurred_at=reply["时间"],
                            source="observed", evidence=msg["内容"][:180] + " / " + reply["内容"][:180],
                            details=details), session, now)
