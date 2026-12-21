"""按话题、聊天场景和字符预算组织生活上下文。"""

import json
import re
from collections import deque
from copy import deepcopy
from datetime import timedelta
from ..core.engine import work_now
from ..life.greetings import says_goodnight
from ..life.scenes import local_detail, sharing_voice, story_context, usable_experience
from ..core.models import SHARE_ACKNOWLEDGEMENT


def farewell_intent(reason, args):
    """区分承接对方的道别和麦麦自己想催睡。"""
    for text in (reason, args.get("chat_anlyze"), args.get("expression_intent")):
        if isinstance(text, str) and re.search(
            r"互道晚安|回应(?:对方|用户)的晚安|(?:对方|用户)(?:刚才|刚|已经)?(?:说|表示|准备|要|想|先|去|困了)"
            r"[^，。！？]{0,10}(?:睡|晚安|道别|明天见)", text
        ):
            return True
    return False


def without_sleep_tail(text):
    """普通话题答完后，识别另起一句的催睡或追问睡意。"""
    boundary = r"(?:^|(?<=[。，！？、,.!?；;|\s]))"
    signoff = (r"(?:你(?:也)?|这回|看完|说完|好了|真的|行了|现在|就)*"
               r"(?:赶紧睡|赶快睡|快点睡|早点(?:去)?睡|快(?:去)?睡|乖乖睡|去睡|闭眼睡|睡觉吧|别熬夜|晚安)"
               r"|你[^，,。！？!?\n「」“”]{0,12}(?:不想睡|不打算睡|还不睡|不肯睡|睡不睡|还没睡)")
    match = re.search(boundary + "(?:" + signoff + r")(?!莲|衣|袋|帽|着)"
                      + r"[^「」“”\n。！？!?]*(?:[。！？!?…\s]*)$", text)
    return text[:match.start()].rstrip("，,、；;| \n") if match else text


GUIDE = (
    "\n【MaiWeave 当前生活】\n"
    "时间参照 now、timezone；计划是安排，simulated 为模拟，reported 为陈述，observed 为观测。"
    "用 maiweave 工具保存变化；记录查 maiweave_query，人物历史查 query_memory。"
    "资料冲突说明修改 ID，明确同意后用 maiweave_confirm_change。"
    "sleep_policy.quiet=true时静默。睡眠中需要陪伴用maiweave_wake，awake=true后回应，false结束本轮。提供reply时用它发送，after_reply=stop为发送后结束。"
    "energy<=25简短接话，普通休息照常聊。作息和疲倦描述的是你自己。对方换了话题就顺着新话题聊，口气随你的状态变化。"
    "person_states 是当时近况，same_chat=false 时承接近况。"
    "读书沿用书名和笔记，原文与感想分别表述；查笔记用 maiweave_books 的 notes、book_id，安排阅读填 book_id。"
    "跨地点用 maiweave_space 查路线，目标填 goal_step_id；梦境说梦见，资讯带出处。\n"
)

LABELS = {"work": "工作与语气", "encounters": "群聊接话","life_images": "已展示图片","chat_arrangements": "聊天约定", "pending_changes": "资料确认", "person_states": "人物近况", "shared_topics": "分享接话",
          "plans": "日程", "schedule_issues": "日程调整", "schedule_notices": "日程通知",
          "bookshelf": "阅读笔记", "profiles": "人物资料", "relationships": "人物关系",
          "anniversaries": "纪念日", "continuity": "生活接续", "goals": "目标",
          "experiences": "近期经历", "environment": "天气与资讯", "places": "地点",
          "dreams": "梦境", "habits": "习惯", "已入账收支": "已入账收支", "虚拟钱包": "虚拟钱包", "通勤车费": "通勤车费"}
OMIT = {"review_state", "score_offset", "score_level", "history", "changes", "memory_id", "memory_revision", "payload", "material"}


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def discovered_tools(items, definitions, names):
    """把宿主本轮搜索命中的麦织工具带进下一次模型请求。"""
    result = list(definitions)
    present = {tool.get("function", {}).get("name") for tool in definitions}
    for item in reversed(items):
        if item.get("item_type") == "UserMessageItem":
            if any(p.get("text", "").startswith(("<message ", "<plugin_proactive_task", "<internal_", "<subagent_result"))
                   for p in item.get("parts", [])):
                break
        if item.get("item_type") != "FunctionCallOutputItem" or item.get("tool_name") != "tool_search":
            continue
        output = item.get("output")
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except ValueError:
                continue
        if not isinstance(output, dict) or output.get("status") != "loaded":
            continue
        query = output.get("query")
        for function in output.get("tools", []):
            name = function.get("name")
            if name in names and name not in present and (query not in names or name == query):
                result.append({"type": "function", "function": function})
                present.add(name)
    return result


def brief(value, chars, count):
    """保留结构化字段，缩短单条文本和列表。"""
    if isinstance(value, str):
        return value if len(value) <= chars else value[:chars] + "…"
    if isinstance(value, list):
        return [brief(row, chars, count) for row in value[:count]]
    if isinstance(value, dict):
        return {key: brief(item, chars, count) for key, item in value.items() if key not in OMIT}
    return value


def select_fields(row, names):
    return {key: row[key] for key in names if key in row and row[key] not in ("", None, [], {})}


def matching_moments(store, session, user, text, now, *, group=False, continuing=False, jokes=False, proactive=False):
    """点名可查旧事，泛指只接近期经历。只读取胜出的两条原文。"""
    terms = set(re.findall(r"(?=(\w{2}))", text[:300]))
    terms.difference_update("继续 上次 昨天 目标 进度 后来 今天 这次 那个 这个 记得 还记 怎么 么样 我们 你说 说的 之前 时候 一下 那次 以前 了吗".split())
    if not terms and not continuing:
        return []
    matches = []
    for i, (key, title, aliases, joke, owner, importance, replayed) in enumerate(store.moment_titles(session, user, group)):
        if joke and not jokes:
            continue
        named = title in text or any(w in text for w in (aliases or "").split("、") if len(w) >= 2)
        score = sum(w in title for w in terms)
        if proactive and not joke and not named and score < 2:
            continue
        if not (named or score or (continuing and not joke and i < store.moment_window)):
            continue
        if (joke and replayed and not named and score < 2
                and replayed > (now - timedelta(hours=6)).isoformat()):
            continue
        matches.append(((named, score, owner == str(user), importance or 0, bool(replayed), -i), key))
    return [store.get("experience", key) for _, key in sorted(matches, reverse=True)[:2]]


def moment_context(row, text, group):
    details = row["details"]
    key = "过去一起玩过的梗" if details.get("共同笑点") else "群里一起做过" if group else "事情"
    item = {key: row["summary"]}
    matched = [w for w in details.get("关联词", "").split("、") if w and w in text]
    if matched:
        item["当时的说法"] = "、".join(matched)
    if not group and (matched or not details.get("共同笑点")):
        item["原话"] = row["evidence"][:120]
    return item


def deduplicate(snapshot):
    """只对已选入上下文的经历去重，独立接续保留背景。"""
    result = deepcopy(snapshot)
    experiences = {row["id"]: row for row in result.get("experiences", [])}
    continuity = result.get("continuity", {})
    for row in continuity.get("continuations", []):
        experience = experiences.get(row.get("experience_id"))
        if experience:
            details = experience.get("details", {})
            if details.get("结果") == row.get("background") or experience.get("summary") == row.get("background"):
                row.pop("background", None)
            if details.get("进度") == row.get("progress"):
                row.pop("progress", None)
    for effect in continuity.get("effects", []):
        for experience in experiences.values():
            if effect.get("reason") and effect["reason"] in (experience.get("summary"), experience.get("details", {}).get("结果")):
                effect.pop("reason", None)
                effect["experience_id"] = experience["id"]
                break
    return result


class ChatContext:
    def __init__(self, plugin):
        self.plugin = plugin
        self.kinds = {}
        self.topics = {}
        self.messages = {}
        self.pending_goodnight = {}
        self.proactive_turns = set()
        self.speakers = {}
        self.wake_candidates = {}
        self.recent = deque(maxlen=10)

    async def identify(self, session):
        if session not in self.kinds:
            streams = await self.plugin.ctx.chat.get_all_streams(platform="all_platforms")
            self.kinds.update({s["stream_id"]: "group" if s.get("group_id") or s.get("is_group_session") else "private" for s in streams})

    def share_story(self, receipt, session, now):
        """发言前重新核对选题，接续进展、共同经历都以这次私聊为准。"""
        p = self.plugin
        if receipt.get("notice") or not receipt.get("experience_id"):
            return ""
        event = p.store.find("experience", receipt["experience_id"])
        if not event or not p.engine.visible(event, session) or not usable_experience(event):
            return ""
        peer = receipt.get("share_peer")
        personal = (peer and self.kinds.get(session) == "private" and p.config.context.people
                    and self.speakers.get(session, peer) == peer and p.living.intimacy(session, peer) >= 2)
        point = event.get("share_point")
        when, update = story_context(p.engine, event, now, p.store.recent_life(session))
        expectation = receipt.get("expectation")
        choice = p.living.open_choice(event, session, now) if personal and not update else ""
        if expectation == "想听回应" and event["details"].get("待选") and not choice:
            expectation = "随手分享"
        sharing = sharing_voice(expectation, receipt.get("playful"))
        if choice:
            sharing += f"还没定：{choice}。"
        if personal and receipt.get("advice_id"):
            prior = p.store.find("share_receipt", receipt["advice_id"])
            sharing += p.living.receipts.previous_choice(session, peer, prior)
        if personal and receipt.get("moment_id"):
            moment = p.store.find("experience", receipt["moment_id"])
            if (moment and moment.get("session_id") == session and not moment["details"].get("群聊")
                    and moment["details"].get("共同经历") == peer):
                label = "一起玩过的梗" if moment["details"].get("共同笑点") else "一起做过的事"
                sharing += f"想起{label}：{moment['summary'][:60]}。"
        sharing += f"{when}。当时的事：{event['summary'][:80]}"
        name = event["details"].get("作品")
        if name and name not in sharing:
            sharing += f"。作品是《{name}》"
        if point and point != event["summary"]:
            sharing += "。在意的是：" + point
        if update:
            sharing += "。" + update
        return sharing[:480]

    def build(self, session, book_id="", text="", stage="Planner", *, followup_ids=None, closing="", chatting=True):
        p = self.plugin
        cfg, now = p.config.context, p.now()
        group = self.kinds.get(session) == "group"
        mode = {1: "精简", 2: "均衡", 3: "丰富"}[cfg.group_mode if group else cfg.private_mode]
        reply = stage == "回复"
        greeting = sharing = ""
        checking_in = False
        if reply and chatting and session in self.proactive_turns:
            # Planner 已清除本轮任务号。沿用本聊天正在发送的分享，别让别的近况盖过选题。
            receipt = next((r for r in p.store.pending_receipts() if r["session"] == session
                            and r["outcome"] == "MaiBot 已受理" and "reply" in r.get("calls", {}).values()), {})
            greeting = receipt.get("greeting_hint", "")
            checking_in = receipt.get("personal") == "问近况"
            if checking_in:
                greeting = "这次只问对方的近况。以前提过的打算别说成已经办到了。"
            if (receipt.get("checkin_user") and self.kinds.get(session) == "private" and cfg.people
                    and self.speakers.get(session, receipt["checkin_user"]) == receipt["checkin_user"]):
                hint = p.presence.private_hint(session, receipt["checkin_user"], now, before=p.engine.time(receipt["created"]))
                if hint:
                    greeting = hint if checking_in else greeting + hint
            sharing = self.share_story(receipt, session, now)
            if greeting or sharing:
                mode = "精简"
                text = ""
        utterance = self.messages.get(session) or text
        short_ack = (self.kinds.get(session) == "private" and chatting and session not in self.proactive_turns
                     and not book_id and SHARE_ACKNOWLEDGEMENT.fullmatch(utterance.strip()))
        if short_ack:
            mode = "精简"
        guide = "\n【此刻的生活】这是你的经历和感受，顺着对方的话聊。计划用将来时，只有记下的梦才说梦见。聊到作品时，具体情节和引文以读过的原文或查到的资料为准。\n" if reply else GUIDE
        budget = (cfg.group_chars if group else cfg.private_chars) - len(closing)
        count, chars = {"精简": (1, 180), "均衡": (3, 300), "丰富": (6, 600)}[mode]
        engine, store = p.engine, p.store
        state = engine.advance(now)
        current = engine.current(now)
        if current and not engine.visible(current, session):
            current = {"summary": "正在处理其他安排", "end": current["end"]}
        work = work_now(current or {}, now)
        working = bool(current and (work or current.get("kind") == "work"
                                    or current.get("kind") == "study" and current.get("routine_id")))
        current = select_fields(current or {}, ("id", "title", "summary", "kind", "status", "end", "location", "book_id", "goal_step_id", "continuation_id", "simulation"))
        awake = p.living.awake_until(now) if p.config.life.schedule_enabled else None
        snapshot = {"now": now.isoformat(timespec="minutes"), "timezone": engine.timezone,
                    "state": {k: state[k] for k in ("location", "energy", "mood")}, "current": current,
                    "sleep_policy": {"sleeping": p.living.sleeping(now), "quiet": p.living.quiet_sleep(now, session), "mode": "按作息生活" if p.config.life.schedule_enabled else "全天候交流",
                                     "awake_until": awake.isoformat() if awake else ""}}
        if greeting or sharing:
            snapshot["current"].pop("title", None)
        from .life_images import asks_progress
        incoming = self.messages.get(session, text)
        response = p.living.receipts.incoming.get((session, self.speakers.get(session, "")), {})
        handled = response.get("recorded_receipt") if response.get("text") == incoming.strip()[:600] else None
        if not group and handled and response.get("handled_receipt") and session not in self.proactive_turns:
            snapshot["本轮分享回应"] = {
                "在忙": f"聊到「{response['topic'][:48]}」时对方要去忙了，可以简单应一声。",
                "接上话": f"对方接着聊起「{response.get('topic', '这次分享')[:48]}」，顺着这句话自然回应。",
                "安慰": f"对方为「{response['topic'][:48]}」这件事安慰了你，照你的性格回应这份心意。"
            }[response["reaction"]]
        note = p.life_images.turn_notes.get(session)
        if note and note[1] == incoming:
            snapshot["本次配图"] = note[2]
        elif not group and not asks_progress(incoming) and any(stream == session for stream, _ in p.life_images.pending_requests):
            snapshot["本聊天的图片"] = "刚才的照片正在准备，做好会直接发过去。接着聊对方的新话题，省去拍照和等图的交代。"
        elif asks_progress(incoming):
            if any(stream == session for stream, _ in p.life_images.pending_requests):
                snapshot["本聊天的图片"] = "照片还在准备，弄好了就发给对方。"
            else:
                receipts = [r for r in store.all("image_delivery") if r["session_id"] == session]
                if receipts:
                    latest = max(receipts, key=lambda r: r["at"])
                    snapshot["本聊天的图片"] = latest["status"] + "，时间 " + latest["at"]
        bedtime = p.living.bedtime(now)
        if bedtime:
            snapshot["sleep_policy"].update(bedtime=bedtime.isoformat(timespec="minutes"),
                                           minutes_until_bed=int((bedtime-now).total_seconds()/60))
        farewell = p.living.farewell(now)
        if farewell and farewell["farewell_session"] == session:
            snapshot["sleep_policy"]["farewell"] = "对方已道别，简短自然地回应晚安，reply 使用 after_reply=stop；本轮发送完毕后继续睡觉。"
        if reply:
            energy, mood = state["energy"], state["mood"]
            snapshot["state"] = {"location": state["location"],
                "体感": "有些累了" if energy <= 30 else "精神不错" if energy >= 70 else "状态还行",
                "心情": "低落" if mood < -15 else "愉快" if mood > 15 else "平静"}
            if state["stress"] >= 65 or mood < -15:
                snapshot["感受"] = "心里还压着事，可以自然流露一点。对方也有烦恼时先听对方说。"
            snapshot.pop("sleep_policy")
            if sharing or checking_in:
                # 已经做完的事发生在当时的地点，不能把下一件活动拼进来。
                snapshot.pop("current")
                snapshot["state"].pop("location")
                work = ""
            else:
                snapshot["current"] = select_fields(snapshot["current"], ("title", "summary", "location", "end"))
            if farewell and farewell["farewell_session"] == session:
                snapshot["道别"] = "对方在跟你道晚安，按平时的口吻回应。"
            elif awake:
                waking = store.get("runtime", "awakening")
                if awake - now <= timedelta(minutes=3):
                    snapshot["睡意"] = "困意又上来了，话说到自然停顿时可以说自己想继续睡了。"
                elif waking.get("woke_at") and now - engine.time(waking["woke_at"]) < timedelta(minutes=5):
                    snapshot["睡意"] = "刚醒来，还有点迷糊，慢慢接上对方的话。"
                else:
                    snapshot["睡意"] = "睡到一半醒来陪聊，声音还带着点睡意。"
            elif p.living.greetings.chatting_late(session, now):
                snapshot["睡意"] = "已经过了平时的睡点，渐渐有点困，顺着眼前的话聊，困的是你自己。"
        snapshot = brief(snapshot, 80, 3)
        pending = [{k: r[k] for k in ("id", "action", "conflicts")} for r in store.all("review")
                   if r["session_id"] == session and r["status"] == "待确认"]
        confirmation = {"pending_changes": [{k: r[k] for k in ("id", "action")} for r in pending[:1]]} if pending else {}
        if not reply and len(guide) + len(dump({**snapshot, **confirmation})) > budget:
            # 小预算优先保留操作关联，地点共用状态中的名称，展示文字取短摘要。
            snapshot.get("sleep_policy", {}).pop("minutes_until_bed", None)
            current = snapshot["current"]
            if current.get("location") == snapshot["state"]["location"]:
                current.pop("location", None)
            current.pop("status", None)
            if current.get("end"):
                current["end"] = engine.time(current["end"]).isoformat(timespec="minutes")
            if awake:
                snapshot["sleep_policy"]["awake_until"] = awake.isoformat(timespec="minutes")
            for fields, names in ((current, ("title", "summary", "location")), (snapshot["state"], ("location",))):
                for name in names:
                    excess = len(guide) + len(dump({**snapshot, **confirmation})) - budget
                    if name in fields and excess > 0:
                        fields[name] = brief(fields[name], max(8, len(fields[name]) - excess - 1), 1)
        base_chars = len(guide) + len(dump(snapshot))
        candidates = []
        def add(key, value, relevant=False):
            if reply and key in {"已入账收支", "通勤车费", "虚拟钱包"}:
                value = {k: v for k, v in value.items() if k not in {"工具", "说明"}}
            if value:
                candidates.append((0 if key == "pending_changes" else 1 if key == "bookshelf" and book_id else 2 if relevant else 3, key, value))
        add("问候", greeting, True)
        if sharing:
            add("本次主动分享", f"只聊一个细节，一两句短话，合计约40字。后续以最新结果为准。{sharing}", True)
        private = self.kinds.get(session) == "private"
        identity = p.config.life.occupation.strip() or (store.find("runtime", "occupation") or {}).get("name")
        if identity and identity != "未设定":
            add("日常身份", identity, current.get("kind") in {"study", "work"})
        recent_life = [] if short_ack or sharing or checking_in else [e for e in store.recent_life(session) if usable_experience(e)]
        if not working:
            recent_work = next((e for e in recent_life[:8]
                                if "手头工作" in e["details"] and
                                0 <= (now - engine.time(e["occurred_at"])).total_seconds() < 3 * 3600), None)
            if recent_work:
                work = "刚才的进展：" + (recent_work["details"].get("班中后续")
                                      or recent_work["details"].get("事情的收尾") or recent_work["summary"])
                if recent_work["details"].get("下次接着做"):
                    work += "；下次接着做：" + recent_work["details"]["下次接着做"]
        if any(word in text for word in ("后来", "上次", "昨天", "完了", "做完", "进展", "进度")):
            finished = [r for r in reversed(engine.plans(session)) if r["status"] == "completed"
                        and (r.get("shift_scene") or {}).get("done")
                        and ("昨天" not in text or (now.date() - engine.time(r["end"]).date()).days == 1)]
            related = next((r for r in finished if r["title"] in text), None)
            if not related:
                terms = re.findall(r"[\w]{2,}", re.sub(r"怎么样|做到哪里|后来|上次|昨天|做完|完了|进展|进度", " ", text))
                related = next((r for r in finished if any(term in r["title"] or term in r["shift_scene"]["task"]
                                                           or term in r["shift_scene"].get("later", "")
                                                           for term in terms)), None)
            if not related and finished and any(word in text for word in ("那件事", "那个后来", "上次课", "上个班")):
                related = finished[0]
            if related:
                scene = related["shift_scene"]
                add("上次进展", {"日期": related["end"][:10], "日程": related["title"],
                               **({"班中后续": scene["later"]} if scene.get("later") else {}),
                               "做到哪里": scene["resolution"], "下次接着做": scene.get("next_shift", "")}, True)
        tone = []
        if state["energy"] <= 30:
            tone.append("累了，说话省力些")
        if state["stress"] >= 60:
            tone.append("有些紧绷，先接眼前的话")
        if state["mood"] < -15:
            tone.append("心里低落，语气收一点")
        speaker = self.speakers.get(session, "")
        familiar = bool(speaker) and cfg.people and p.living.intimacy(session, speaker) >= 2
        close = private and familiar
        if group and reply and familiar and chatting:
            add("群聊语气", "和当前发言人熟悉，语气可以亲切些，只聊群里公开说过的事。", True)
        leaving = says_goodnight(utterance) or re.search(
            r"明天见|下次聊|再见|回头聊|晚点聊|不聊了|先这样|我先(?:走|撤|忙)|我去忙|先去忙|我(?:准备|要|先)(?:去)?睡|别问|不想聊", utterance)
        relaxed = (chatting and session not in self.proactive_turns and not tone and not working and not leaving
                   and not re.search(r"别开玩笑|别闹|认真点|难过|伤心|崩溃|委屈|求助|去世|生病", utterance)
                   and not closing and not awake and "道别" not in snapshot and "睡意" not in snapshot)
        if work:
            if stage == "回复":
                tone.insert(0, "这是你自己的近况。对方问候时，用第一人称挑一件事随口聊一两句")
            tone.append("对方关心时可以说说心里话" if close else "对方问起再简短说说手头的事")
        if work or tone:
            add("work", "；".join(filter(None, [*tone, work])), True)
        if any(w in text for w in ("多少钱", "花了多少", "赚了多少", "挣了多少", "收支", "流水", "对账", "余额", "领了多少", "借款", "还款")):
            ledger = {"单位": engine.wallet.currency_name, "工具": "maiweave_wallet",
                      "最近流水": engine.wallet.recent_payments(session if private else "", self.speakers.get(session) if private else "", 4)}
            if private:
                ledger["余额"] = engine.wallet.account()["balance"]
            add("已入账收支", ledger, True)
        if (private and chatting and session not in self.proactive_turns
                and response.get("gift") and response["text"] == incoming.strip()):
            gift = f"这次的{response['gift']}{engine.wallet.currency_name}是对方送的零花钱，已经收下，和之前的借款分开。"
            if reply:
                note = "\n" + gift + "直接收下，按你的性格回应这份心意，无需再问是否要还。别承诺还钱，也别提旧账。"
                closing += note
                budget -= len(note)
            else:
                add("收到零花钱", gift + "不用还，直接回应，无需再调用钱包。", True)
        elif private:
            requests = [r for r in engine.wallet.request_summaries() if r["session"] == session
                        and r["user"] == self.speakers.get(session)]
            if (any(w in text for w in ("车费", "路费", "坐车的钱"))
                    or re.search(r"(?:转给你|给你转了?|转你|给你发了?|发给你|发你|给你|借你|借给你)\s*[0-9]", incoming)):
                offers = engine.wallet.commute_requests(session, self.speakers.get(session), now)
                if offers:
                    add("通勤车费", {**select_fields(offers[0], ("id", "title", "amount", "departure")),
                                    "工具": "maiweave_wallet", "说明": "结合前文，明确借出用 lend，赠送用 give，意图不清先问清楚。超过出发时间先改班。"}, True)
            if requests and any(w in text for w in ("借", "钱", "还款", "给你", "送你", "工资", "元", engine.wallet.currency_name)):
                owed = sum(r["owed"] for r in requests if r["status"] == "借入")
                add("虚拟钱包", {"货币名称": engine.wallet.currency_name, "余额": engine.wallet.account()["balance"],
                    "目前合计欠对方": owed, "说明": "合计已包含全部未还借款，别再累加聊天里的旧金额。", "最近借款":
                    select_fields(requests[-1], ("id", "title", "amount", "status", "owed")), "工具": "maiweave_wallet"}, True)
        def rows(category):
            return [r for r in store.all(category) if engine.visible(r, session)]
        def people(rows):
            return sorted(rows, key=lambda row: row.get("user_id") != self.speakers.get(session))
        schedule_topic = any(w in text for w in ("安排", "日程", "明天", "约", "取消", "计划", "几点", "去哪", "出门", "上班", "下班", "排班", "工作"))
        reading_topic = bool(book_id) or any(w in text for w in ("书", "阅读", "章节", "读到"))
        people_topic = any(w in text for w in ("生日", "纪念日", "称呼", "资料", "关系"))
        continuation_topic = any(w in text for w in ("继续", "上次", "昨天", "目标", "进度", "后来"))
        experience_topic = any(w in text for w in ("经历", "做了什么", "干了什么", "最近", "今天", "感想"))
        world_topic = any(w in text for w in ("天气", "下雨", "公园", "图书馆", "地点", "新闻", "出门", "见闻", "上网", "查资料", "网页"))
        discoveries = p.world.discoveries(session, text) if cfg.environment else []
        world_topic = world_topic or any(r["relevant"] for r in discoveries)
        # 确认中的修改始终带上 ID，供当前对话继续确认流程。
        add("pending_changes", pending, True)
        if not reply and not group and cfg.sharing and p.config.proactive.enabled and re.search(
                r"别找|别打扰|别联系|别主动|免打扰|不要.*(?:联系|消息|打扰)|忙|开会|出差|没空|有空|再聊|静静|独处|再找我|可以联系", text):
            add("联系时间", "对方说明何时没空、恢复联系或想暂停主动消息时，用 maiweave_person_state 记录状态和结束时间 until。要求别主动发消息选免打扰，忙碌保留约定。允许恢复联系只是解除限制，只有明确约好到时联系才另建跟进。", True)
        if cfg.people:
            states = people(p.presence.context(session, now))
            if reply:
                states = [select_fields(r, ("user_id", "statement", "activity", "said_at")) for r in states]
            add("person_states", states, True)
        add("encounters", p.presence.encounter_context(session, self.speakers.get(session, ""), now, group, offer=stage == "Planner"), True)
        if cfg.sharing and p.config.proactive.enabled and not sharing:
            acknowledgement = SHARE_ACKNOWLEDGEMENT.fullmatch(text.strip())
            if not acknowledgement and not short_ack:
                topics = p.living.receipts.context(session, now, utterance, handled)
                for topic in topics:
                    if topic["id"] == handled:
                        topic["本句接话已记录"] = True
                add("shared_topics", topics, True)
        if cfg.people and chatting and (private or group) and utterance and not short_ack and session not in self.proactive_turns:
            shared = matching_moments(store, session, speaker, utterance, now, group=group,
                                      continuing=continuation_topic and private, jokes=(close or group) and relaxed)
            if shared:
                add("一起经历过", [moment_context(r, utterance, group) for r in shared], True)
        if reply and relaxed and not short_ack:
            answered = ""
            if (close and cfg.sharing and p.config.proactive.enabled and p.presence.private_notes
                    and response.get("text") == utterance.strip()[:600]
                    and not re.search(r"[?？]|怎么|为什么|你呢|帮我", utterance)):
                recent = p.living.receipts.recent(session, now, timedelta(hours=2))
                last = recent[0] if recent else {}
                if (speaker and last.get("checkin_user") == str(speaker)
                        and (not last.get("responded_at") or last["responded_at"] == response.get("at"))):
                    answered = p.presence.private_hint(session, speaker, now,
                        before=engine.time(last["created"]), answer=utterance)
            if answered:
                add("刚才问起的近况", answered, True)
            else:
                add("闲聊口吻", ("对方说自己的事，先接住刚说的细节。聊得来就顺着聊，真好奇再问一句，别为了交代自己的日程找理由离场。"
                                 if close else "对方倾诉或求助先认真听。")
                    + "轻松时可以接梗，沿用刚说过的事实，旧梗只借说法。对方没接就收。", True)
        if p.config.diary.chat_images_enabled:
            add("已展示图片", [{"描述": r["description"], "发送时间": r["at"]} for r in p.life_images.context(session)], True)
        if cfg.reading and (reading_topic or mode != "精简"):
            shelf = p.books.context(book_id=book_id)
            if book_id:
                shelf["books"] = [b for b in shelf["books"] if b["id"] == book_id]
            if shelf["books"] or shelf["notes"]:
                add("bookshelf", shelf, reading_topic)
        if cfg.schedule:
            add("chat_arrangements", p.chat_schedule.context(now, session), True)
        if cfg.schedule and (schedule_topic or mode != "精简"):
            add("plans", [{k: r[k] for k in ("id", "title", "kind", "start", "end", "status", "location", "book_id", "goal_step_id")}
                          for r in engine.plans(session) if r["id"] != current.get("id") and r["status"] in {"scheduled", "active", "paused", "awaiting_confirmation", "blocked"}], schedule_topic)
            add("schedule_issues", rows("schedule_issue")[-count:], schedule_topic)
            add("schedule_notices", rows("schedule_notice")[-count:], schedule_topic)
        if cfg.people and (people_topic or mode != "精简"):
            add("profiles", people([r for r in rows("profile") if r["session_id"] == session]), people_topic)
            add("relationships", people([r for r in rows("relationship") if r["session_id"] == session]), people_topic)
            add("anniversaries", [r for r in p.anniversaries.upcoming(now.date(), session) if r["days_left"] <= 30], people_topic)
        if cfg.continuity and (continuation_topic or mode != "精简"):
            continuity = p.continuity.context(session, now)
            if not p.config.continuity.semantic_learning:
                continuity.pop("preferences", None)
            if not p.config.continuity.outcomes_enabled:
                continuity.pop("continuations", None)
            memories = []
            for row in continuity.get("continuations", []):
                named = any(row.get(key) and row[key] in text for key in ("subject", "activity"))
                if row.get("completed") and not (continuation_topic or named):
                    continue
                item = select_fields(row, ("id", "activity", "subject", "next_action", "next_date", "experience_id", "completed", "location"))
                details = row.get("details", {})
                item["progress"] = local_detail(details.get("进度"))
                item["background"] = local_detail(details.get("结果") or details.get("过程"))
                event = store.find("experience", row.get("experience_id", ""))
                if event and engine.visible(event, session):
                    item["source"] = event["source"]
                memories.append(item)
            continuity["continuations"] = memories
            effect_fields = ("id", "reason") if reply else ("id", "reason", "mood", "stress", "started_at", "expires_at")
            continuity["effects"] = [select_fields(row, effect_fields)
                                     for row in continuity.get("effects", [])]
            add("continuity", {k: v[-count:] for k, v in continuity.items() if v}, continuation_topic)
            if p.config.continuity.goal_planning:
                add("goals", [g for g in rows("goal") if g["status"] == "active"], continuation_topic)
        if cfg.experiences and chatting and not short_ack and not greeting and re.search(
                r"你.{0,12}(?:遇见|碰见|碰到|店员|同事|同学|顾客|客人|老板|师傅)|那(?:位|个|家)|上次|后来|还记得", utterance):
            # 只取问到的人的相遇片段。不要让相同职业、不同地点的近事挤掉前情。
            terms = set(re.findall(r"(?=(\w{2}))", utterance[:200])) - {"那个", "那位", "那家", "后来", "上次", "今天", "记得"}
            matches = []
            for e in store.encounters("" if group else session, now):
                details = e["details"]
                score = sum(w in details["遇见的人"] or w in details.get("地点", "") for w in terms)
                if score and usable_experience(e):
                    matches.append((score, e))
            if matches:
                experience_topic = True
                best = max(score for score, _ in matches)
                recent_life = [{**e, "details": select_fields(e["details"], ("地点", "遇见的人", "互动"))}
                               for score, e in matches if score == best][:3]
        if cfg.experiences and (experience_topic or mode != "精简"):
            add("experiences", [select_fields(e, ("id", "summary", "occurred_at", "source", "evidence", "details"))
                                for e in recent_life if "书名" not in e["details"]][:count], experience_topic)
        elif cfg.experiences and group and chatting and relaxed:
            terms = set(re.findall(r"(?=(\w{3}))", utterance[:300])) - {"怎么样", "有没有", "我觉得", "不知道", "是不是"}
            related = next((e for e in recent_life if not e["session_id"] and e["source"] == "simulated"
                            and "书名" not in e["details"] and any(w in e["summary"] for w in terms)), None)
            if related:
                add("聊到的近况", select_fields(related, ("summary", "occurred_at")), True)
        if cfg.environment and (world_topic or mode != "精简"):
            environment = p.world.context(now)
            environment["discoveries"] = discoveries
            add("environment", {k: v for k, v in environment.items() if v and
                ((k == "weather" and p.config.world.weather_enabled) or (k == "news" and p.config.world.news_enabled) or (k in {"readings", "discoveries"} and p.config.world.search_enabled))}, world_topic)
            if p.config.world.places_enabled and p.config.world.search_enabled:
                places = sorted(p.world.planning_places(), key=lambda row: (row["name"] not in text, not bool(row.get("source_url"))))
                add("places", [{"name": r["name"], "outdoor": r["outdoor"]} for r in places], world_topic)
        if cfg.dreams:
            if p.config.dreams.enabled and ("梦" in text or mode == "丰富"):
                add("dreams", [r for r in rows("dream") if r["status"] == "已生成"][-count:], "梦" in text)
            if p.config.rhythm.habits_enabled and ("习惯" in text or mode == "丰富"):
                add("habits", [r for r in rows("habit") if r["active"] and r["enabled"]], "习惯" in text)
        sections, omitted = [], []
        for priority, key, value in sorted(candidates, key=lambda item: item[0]):
            before = len(dump(snapshot))
            # 缩短文本、减少条目时保持完整 JSON，详情仍由查询工具提供。
            options = [brief(value, 480 if key == "本次主动分享" else chars, count), brief(value, min(chars, 120), 1)]
            if key == "已入账收支":
                options.insert(0, brief(value, 80, 4))
            if key == "pending_changes":
                options.append([{k: row[k] for k in ("id", "action")} for row in value[:1]])
            if key == "shared_topics":
                options.append([{"id": value[0]["id"], "topic": value[0]["topic"][:80],
                                 **select_fields(value[0], ("说的是", "本句接话已记录"))}])
            for selected in options:
                candidate = deduplicate({**snapshot, key: selected})
                if (len(guide) + len(dump(candidate)) <= budget
                        and (priority <= 1 or len(dump(candidate)) - before <= budget // 2)):
                    snapshot = candidate
                    break
            else:
                omitted.append(LABELS.get(key, key))
        sections = [{"category": LABELS.get(key, key), "chars": len(dump({key: snapshot[key]})) - 1}
                    for _, key, _ in candidates if key in snapshot]
        if stage == "Planner":
            if followup_ids is not None and not handled:
                followup_ids.extend(row["id"] for row in snapshot.get("shared_topics", []))
            p.presence.offered_context(session, self.speakers.get(session, ""), now, bool(snapshot.get("encounters") and snapshot["encounters"][0].get("stage") == "群里遇见"))
        result = guide + dump(snapshot) + closing
        self.recent.appendleft({"at": now.strftime("%m-%d %H:%M:%S"), "session": session,
            "chat": "群聊" if group else "私聊", "stage": stage, "mode": mode, "chars": len(result), "budget": budget + len(closing),
            "detail": "；".join([f"规则与当前状态 {base_chars} 字符（{base_chars / len(result):.0%}）", *[f"{s['category']} {s['chars']} 字符（{s['chars'] / len(result):.0%}）" for s in sections]]),
            "omitted": "、".join(omitted) or "无", "sections": sections, "base_chars": base_chars})
        return result
