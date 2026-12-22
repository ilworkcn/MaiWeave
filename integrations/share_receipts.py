"""通过 MaiBot 的主动任务和工具回执核对交流结果。"""

import json
import re
import asyncio
from uuid import uuid4
from datetime import datetime, timedelta

from .host import log_delivery, query, send_details
from ..core.models import SHARE_ACKNOWLEDGEMENT, SHARE_CONTEXT_WINDOW, RelationshipChange, ShareDecision, ShareReaction
from ..core.wallet import Wallet
from ..life.scenes import topic_terms
from .usage import generate, _once

EARLY_REPLY_LIMIT = 8
SHARE_STYLE = "按平时的口吻写一两句聊天原话，合计约40字。只讲一个细节，时间按这件事发生的时段，拿不准就省略。省去工序和总结，不催回复。"
GREETING_STYLE = "只写此刻发给对方的一两句问候。按平时的口吻，只接一个话题，省去起居流程和状态汇报。"

TASK = re.compile(r'^<plugin_proactive_task id="(proactive:ilworkcn\.maiweave:\d+)" plugin_id="ilworkcn\.maiweave">')


def planner_task(items):
    """识别最近触发本轮的任务，普通聊天和其他插件任务各自开始新一轮。"""
    for item in reversed(items):
        if item.get("item_type") == "FunctionCallOutputItem" and item.get("tool_name") == "stop":
            break
        if item.get("item_type") != "UserMessageItem":
            continue
        text = "".join(p.get("text", "") for p in item.get("parts", []) if p.get("type") == "text")
        if text.startswith("<plugin_proactive_task"):
            match = TASK.match(text)
            return match[1] if match else ""
        if text.startswith("<message ") and 'is_self_message="true"' in text.partition(">")[0]:
            continue
        if text.startswith(("<message ", "<subagent_result", "<internal_")):
            break
    return ""


def current_task_items(items, task):
    """旧的主动指令只代表当时的意图，聊过什么以真实消息为准。"""
    kept = []
    for item in items:
        if item.get("meta", {}).get("item_id") == "maiweave-life-context":
            continue
        parts = item.get("parts") or []
        if item.get("item_type") == "UserMessageItem" and len(parts) == 1 and parts[0].get("type") == "text":
            text = parts[0].get("text", "")
            match = TASK.match(text)
            if match and match[1] != task and text.endswith("</plugin_proactive_task>"):
                continue
        kept.append(item)
    return kept


def output_summary(items):
    """按原生响应条目统计正文、推理与实际工具调用。"""
    body = sum(len(part.get("text", "")) for item in items
               if item.get("item_type") == "AssistantMessageItem" for part in item.get("parts", []))
    reasoning = sum(len(part) for item in items if item.get("item_type") == "ReasoningItem"
                    for part in (*item.get("text_parts", []), *item.get("summary_parts", [])))
    calls = [item["tool_call"]["func_name"] for item in items if item.get("item_type") == "FunctionCallItem"]
    return f"正文 {body} 字；可见推理 {reasoning} 字；工具调用：{'、'.join(calls) if calls else '无'}"


async def short_reply(ctx, session, situation, fallback="", *, timeout_ms=12000):
    """短消息沿用当前聊天的人设和说话方式。"""
    try:
        result = await ctx.maisaka.reply.generate(session, situation,
            format_instruction="按你平时和对方聊天的口吻说一句短话，直接给出要发的原话。", timeout_ms=timeout_ms)
        if result.get("success") and result.get("text", "").strip():
            return result["text"].strip()
    except Exception as error:
        ctx.logger.warning("生成聊天短句失败：%s", error)
    return fallback


async def failure_reply(ctx, session, fallback):
    """任务已结束，报信只说明自己的执行结果。"""
    text = await short_reply(ctx, session,
        f"你是办事的一方。把这句改成自己的口吻发给对方，保留原意和人称，只说本次结果：{fallback}", fallback)
    if re.search(r"稍后|过会|晚点|回头|等我|再.{0,8}(?:告诉|跟你|和你|试|查|发|传|回你)|我知道了|收到[啦了]|我明白了", text):
        return fallback
    return text


class ShareReceipts:
    def __init__(self, store, ctx, engine=None, config=None):
        self.store = store
        self.ctx = ctx
        self.engine = engine
        self.config = config
        self.turn = {}
        self.incoming = {}
        with store.db:
            for row in store.all("share_receipt"):
                if row["outcome"] == "生成中":
                    if "history_after" in row:
                        row.update(outcome="待核对", delivery="等待核对钱包报信")
                    else:
                        row.update(outcome="已中断", delivery="上次生成随插件停止而中断", finished_at=datetime.now().astimezone().isoformat())
                    store.put("share_receipt", row)

    def accept(self, task, row, now):
        with self.store.db:
            self.store.put("share_receipt", {**row, "id": task, "created": now.isoformat(), "calls": {},
                                            "outcome": "MaiBot 已受理", "delivery": "等待 Planner 处理"})

    async def recent_chat(self, session):
        history = await query(self.ctx, "Messages", filters={"session_id": session, "is_command": False},
                                        order_by="-timestamp", limit=10)
        bot = (self.store.find("runtime", "chat_schedule:" + session) or {}).get("bot_id")
        recent = []
        for item in reversed(history or []):
            account = item.get("account_id") or bot
            own = account and str(item.get("user_id")) == str(account)
            recent.append({"人物": "自己" if own else item["user_nickname"],
                           "内容": item["processed_plain_text"][:500], "时间": item["timestamp"]})
        return recent

    @staticmethod
    def interest(row):
        """区分这次真实追问的方向，不把客套话、角色自己的推测写成人物偏好。"""
        text = row.get("response_text") or ""
        if re.search(r"不想|不用|别再|不感兴趣|没兴趣|先别|不需要|没听懂|没看懂", text):
            return ""
        if re.search(r"我选|我投|我更喜欢|要不试试|不如试试|我觉得.{1,10}(?:更好|更合适)", text):
            return "参与选择"
        if re.search(r"怎么(?:做|画|弄|挑|选|搭|想|织|折|拍|种|煮|调|处理)|为什么|具体讲|仔细讲|(?:说说|看看|想看)过程|后来呢", text):
            return "追问过程"
        if re.search(r"想看|给我看|发.{0,5}(?:照片|张图|给我看)|什么样|啥样|拍给我|看看成品", text):
            return "想看样子"
        return row.get("topic_interest", "")

    def previous_choice(self, session, user, receipt):
        """只接原私聊里对同一件作品的选择，不把建议当成制作结果。"""
        if (not user or not receipt or receipt.get("session") != session
                or str(receipt.get("response_user", "")) != str(user) or receipt.get("followup") != "answered"):
            return ""
        event = self.store.find("experience", receipt.get("experience_id", ""))
        options = event and event.get("details", {}).get("待选")
        if not isinstance(options, str) or not options or event.get("session_id") not in {"", session}:
            return ""
        # 只带回原选项里的字，不带走后半句一起说的私事。
        for clause in re.split(r"[，。！？,!?；;\n]", receipt.get("response_text") or ""):
            match = re.fullmatch(r"(?:我选|我投|我更喜欢|我觉得|那就|选)?(.{2,20}?)(?:更好|更合适|一票|吧|呀|啦)?", clause.strip())
            if match and match[1] in options and not re.search(r"还是|或者|[、/]", match[1]):
                return f"上次对方选了「{match[1]}」。这次聊实际做成的样子。"
        return ""

    def share_feedback(self, session, now):
        """只用本聊天已送达的分享和追问，区分想看作品与自动配图。"""
        rows = [r for r in self.recent(session, now) if not r.get("notice")][:4]
        if not rows:
            return []
        photos = {d["experience_id"]: d["at"] for d in self.store.all("image_delivery")
                  if d["session_id"] == session and d.get("request_message_id") and not d.get("share_id")
                  and d["status"] == "已发送"}
        feedback = []
        for row in rows:
            reply = row.get("response_text") or row.get("response") or row.get("observation") or "暂无"
            at = photos.get(row.get("experience_id"))
            asked = at and self.time(row["sent_at"], now.tzinfo) <= self.time(at, now.tzinfo) <= now
            if asked:
                reply = "后来要过这件东西的图。" + reply
            item = {"内容": (row.get("sent_text") or row.get("topic", ""))[:110], "回应": reply[:60]}
            if interest := self.interest(row) or ("想看样子" if asked else ""):
                item["这次回应"] = interest
            if row.get("playful"):
                item["打趣后接话"] = row.get("followup") in {"answered", "closed"} or bool(row.get("topic_echo"))
            feedback.append(item)
        return feedback

    async def decide(self, session, intents, now, config, recipient=None):
        recipient = recipient or {"场景": "私聊"}
        guide = (
            "判断这次生活经历是否值得现在主动告诉对方，输出JSON。发送时send=true，candidate填候选序号（从1开始）；等待时send=false，省略candidate。reason用一句中文说明，最多300字。"
            "先想对方听了能接住什么。优先选对方关心过的进展、两人都记得的事、值得一起选的事，也可以分享单纯的喜欢。"
            "普通、熟悉关系看共同兴趣和新发现；亲近的人也能分享小心思。亲密本身不足以选中一件事。"
            "刚聊过烦心事，给对方留点空间。想看样子只说明对那件成品有兴趣；问做法再接过程，参与选择再告诉对方结果。"
            "群聊按本群话题判断。有效亲密度沿用插件关系计算，0普通、1熟悉、2亲近、3亲密；本聊天互动描述当前聊天的积累。"
            "关系手动设置作为用户偏好，原生画像提供人物资料。"
            "看实际发过的话。换个物件又讲一遍同样的反转也算重复，只有一句包袱、例行汇报或旧感想就等。没听懂要补背景，简单夸奖只算接话。"
            "实际分享和标成自己的话都出自你，不能算对方回应过或感兴趣。同一件事换种形式讲也算重复，除非有了值得说的新变化。同类话题多次没接上时换个话题。一次未回可以等，连续多次未回留些空间。reason说明对这个人的发送或等待缘由。"
            f"当前时间={now.isoformat()}。"
        )
        if recipient.get("闲聊"):
            guide = ("对方是亲近的人（2亲近、3亲密）。间隔与未回复情况以本次候选为准，聊天摘录用于了解之前的话题。"
                     "按人设决定想不想开口，有牵挂可以轻声表达；对方说过需要空间或自己想安静时选沉默。"
                     "输出JSON，send表示是否开口，candidate填1，reason简述缘由。"
                     f"当前时间={now.isoformat()}。")
        elif config.diary.chat_images_enabled and config.diary.image_service_enabled:
            guide += "image表示是否配图。对方想看的那件作品有成品时优先配图，问候、提醒和抽象感受为false。"
        else:
            guide += "这次只能发文字。若唯一理由是对方以前想看图，选等待。"
        state = self.engine.state()
        sent = self.share_feedback(session, now)
        missed = sent and sent[0].get("打趣后接话") is False
        playful = (not recipient.get("闲聊") and not missed and state["energy"] > 30
                   and state["stress"] < 60 and state["mood"] >= -15)
        if playful:
            guide += ("你心情不错。" if state["mood"] > 15 else "你心情平静。")
            guide += ("playful默认false。对方也在接梗或这件事本身就好笑时，偶尔选playful=true。"
                      "只拿自己的事打趣，亲近私聊可接双方玩过的梗。没接就收，倾诉或求助时别逗。")
        if recipient["场景"] == "私聊" and not recipient.get("闲聊"):
            guide += "私聊expectation按此刻的心思填。还在做选择、真想听对方看法选想听回应，受委屈想倾诉选想被安慰，其余随手分享。已办完的事别再让人选。"
        budget = config.context.group_chars if recipient["场景"] == "群聊" else config.context.private_chars
        labels = ("\n本次分享：", "\n接收对象：", "\n相关记忆：", "\n最近聊天：")
        available = budget - len(guide) - sum(map(len, labels))
        # 四段资料共用现有场景预算，最近消息从新到旧排列。
        sizes = (available * 2 // 5, available // 4, available * 3 // 20)
        sizes = (*sizes, available - sum(sizes))
        history = list(reversed(await self.recent_chat(session)))
        person = {key: value for key, value in recipient.items() if key != "当前聊天相关记忆"}
        portions = [f"候选{i}：" for i in range(1, len(intents) + 1)]
        per_item = (sizes[0] - sum(map(len, portions)) - len(intents)) // len(intents)
        choices = "\n".join(label + intent[:per_item] for label, intent in zip(portions, intents))
        sent_size = (sizes[3] - len("实际分享：；聊天：")) // 2
        recent = ("实际分享：" + json.dumps(sent, ensure_ascii=False)[:sent_size]
                  + "；聊天：" + json.dumps(history, ensure_ascii=False))
        values = (choices, json.dumps(person, ensure_ascii=False),
                  json.dumps(recipient.get("当前聊天相关记忆", []), ensure_ascii=False), recent)
        prompt = guide + "".join(label + value[:size] for label, value, size in zip(labels, values, sizes))
        def validate(decision):
            if decision.send and decision.candidate > len(intents):
                raise ValueError(f"请选择1至{len(intents)}之间的候选序号")
        decision = await generate(self.ctx, self.store, config, "分享判断", prompt, ShareDecision, validate=validate, max_chars=budget)
        if not playful or decision.expectation != "随手分享":
            decision.playful = False
        return decision

    async def express(self, session, intent, row, now, *, can_report=None):
        """通过原生 Replyer 生成分享，发送回执用于结算额度。"""
        row = {**row, "id": f"express:{uuid4().hex}", "created": now.isoformat(),
               "calls": {}, "outcome": "生成中", "delivery": "正在组织这次分享"}
        with self.store.db:
            self.store.put("share_receipt", row)
        stage = "生成失败"
        try:
            thread = self.store.find("thread", row["thread_id"]) if row.get("thread_id") else None
            if row["record_id"].startswith(("wallet:", "repayment:", "installment:")):
                facts = row["topic"]
                text = await short_reply(self.ctx, session,
                    f"用自己的口吻说这件事：{facts} 保留借还方向、每笔阿拉伯数字和货币名称。", facts)
                action = row["record_id"].split(":")[0]
                meaning = {"wallet": r"借我|借给我|向你借|跟你借|能借|可以借",
                           "repayment": r"还清|还完|都还给|全还给", "installment": r"还欠|还差|剩下|还剩"}[action]
                if (re.findall(r"\d+", text) != re.findall(r"\d+", facts)
                        or self.engine.wallet.currency_name not in text or not re.search(meaning, text)):
                    text = facts
            else:
                reference = intent
                style = "写一条可以直接发给聊天对象的即时消息。全文一到两句话，一段纯文本。按角色平时的口吻说。约好的回信直接给答案，生活分享讲清来由和最想说的地方；最近聊天只用来接话。"
                if row.get("experience_id") and not row.get("notice"):
                    style = SHARE_STYLE
                if row.get("personal"):
                    style = "用角色平时的口吻只说一句简短的私聊原话，给对方留空间。"
                if thread and (thread.get("plan_id") or thread.get("agreed_time")):
                    style = "交付一条发给眼前这个人的聊天气泡，直接用第一人称和对方说话。问结果就一句话答出具体结果，到句号收住；问做法才简短讲步骤。"
                    if thread.get("agreed_time"):
                        style = "只发此刻赴约的那一句话，直接聊约好的事。时态以本次发言任务为准。"
                    reference = f"{style}\n这条私聊的依据：{intent}\n请直接写聊天气泡里的原话。"
                elif row.get("greeting_hint"):
                    style = GREETING_STYLE
                else:
                    context = await self.recent_chat(session)
                    reference = "最近聊天：" + json.dumps(context, ensure_ascii=False) + "\n本次发言任务：" + intent
                result = await self.ctx.maisaka.reply.generate(
                    session, reference,
                    format_instruction=style,
                    timeout_ms=95000)
                if not result["success"]:
                    raise RuntimeError(result.get("error") or "回复生成失败")
                text = result["text"].strip()
                if not text:
                    raise RuntimeError("回复生成结果为空")
            thread = self.store.find("thread", row["thread_id"]) if thread else None
            if thread and (thread.get("plan_id") or thread.get("care_user")) and can_report and not can_report(thread):
                row.update(outcome="稍后再聊", delivery="日程或聊天已有更新，重新核对约定")
                return
            if can_report and (row.get("personal") or not row.get("notice")) and not can_report():
                row.update(outcome="稍后再聊", delivery="对方的近况或聊天有了变化")
                return
            if not Wallet(self.store).current_notice(row, now):
                row.update(outcome="稍后再聊", delivery="这笔生活费的情况已经更新")
                return
            stage = "发送失败"
            if row["record_id"].startswith(("wallet:", "repayment:", "installment:")):
                previous = await query(self.ctx, "Messages", filters={"session_id": session},
                                                 order_by="-id", limit=1)
                row["notice_text"] = text
                row["history_after"] = previous[0]["id"] if previous else 0
                with self.store.db:
                    self.store.put("share_receipt", row)
                stage = "待核对"
            result = await send_details(self.ctx, text, session)
            if not result["sent"]:
                stage = "发送失败"
                raise RuntimeError(result.get("error") or "MaiBot 返回发送失败")
            sent_at = datetime.now(now.tzinfo)
            row.update(outcome="实际已发送", delivery=f"{sent_at:%H:%M:%S} 已确认投递",
                       sent_at=sent_at.isoformat(), message_id=result["message_id"], sent_text=text[:600])
        except asyncio.CancelledError:
            if stage == "待核对":
                row.update(outcome="待核对", delivery="等待核对钱包报信")
            else:
                row.update(outcome="已中断", delivery="生成或发送随插件停止而中断")
            raise
        except Exception as error:
            row.update(outcome=stage, delivery=str(error))
            raise
        finally:
            row["finished_at"] = datetime.now(now.tzinfo).isoformat()
            row.pop("greeting_hint", None)
            with self.store.db:
                self.store.put("share_receipt", row)

    def observe(self, session, items):
        task = self.turn.pop(session, "")
        row = self.store.find("share_receipt", task) if task else None
        if not row or row["session"] != session or row["outcome"] != "MaiBot 已受理":
            return
        calls = [item["tool_call"] for item in items if item.get("item_type") == "FunctionCallItem"]
        if row.get("execution_plan"):
            row["calls"].update({call["call_id"]: call["func_name"] for call in calls})
            with self.store.db:
                self.store.put("share_receipt", row)
            return
        if len(calls) == 1 and calls[0]["func_name"] == "wait" and not row["calls"] and (
                row.get("personal") or not (calls[0].get("args") or {}).get("seconds")):
            row.update(outcome="Planner 选择沉默", delivery="Planner 选择结束本轮，未发送消息",
                       finished_at=datetime.now().astimezone().isoformat())
        if not any(item.get("item_type") == "FunctionCallItem" for item in items) and not row["calls"]:
            row.update(outcome="Planner 未调用工具", delivery=output_summary(items) + "。本轮尚无发送回执",
                       finished_at=datetime.now().astimezone().isoformat())
        for item in items:
            call = item.get("tool_call", {})
            if item.get("item_type") == "FunctionCallItem" and call.get("func_name") in {"stop", "reply", "send_emoji"}:
                row["calls"][call["call_id"]] = call["func_name"]
        with self.store.db:
            self.store.put("share_receipt", row)

    async def refresh(self, now, session=None):
        for row in self.store.pending_receipts():
            if row.get("execution_plan") or (session is not None and (row["session"] != session or row["outcome"] != "MaiBot 已受理")):
                continue
            if row["outcome"] == "待核对":
                try:
                    messages = await query(self.ctx, "Messages", filters={"session_id": row["session"],
                        "processed_plain_text": row.get("notice_text", row["topic"])}, order_by="-id")
                except (RuntimeError, OSError, TimeoutError) as error:
                    self.ctx.logger.warning("钱包报信等待下次核对：%s", error)
                    continue
                match = next((m for m in messages or [] if m["id"] > row["history_after"]
                              and m.get("account_id") and m["user_id"] == m["account_id"]), None)
                if match:
                    row.update(outcome="实际已发送", delivery="已从聊天记录确认投递", sent_at=match["timestamp"],
                               sent_text=row.get("notice_text", row["topic"]), message_id=match["message_id"])
                else:
                    row.update(outcome="已中断", delivery="聊天记录中未找到这次钱包报信")
                row["finished_at"] = datetime.now(now.tzinfo).isoformat()
                with self.store.db:
                    self.store.put("share_receipt", row)
                continue
            if row["outcome"] != "MaiBot 已受理":
                continue
            stops = False
            failure = ""
            complete = True
            query_failed = False
            for call_id, name in row["calls"].items():
                try:
                    result = await query(self.ctx, "ToolRecord", filters={
                        "session_id": row["session"], "tool_id": call_id}, single_result=True)
                except (RuntimeError, OSError, TimeoutError) as error:
                    self.ctx.logger.warning("主动交流等待下次核对工具回执：%s", error)
                    query_failed = True
                    continue
                if not result or result.get("tool_name") != name:
                    complete = False
                    continue
                data = json.loads(result["tool_data"])
                if name == "stop":
                    stops = data["success"]
                    continue
                meta = data.get("metadata") or {}
                segments = meta.get("send_results") or (data.get("structured_content") or {}).get("send_results", [])
                if (any(part.get("success") for part in segments) or meta.get("sent_message_ids")
                        or (name == "send_emoji" and data["success"])):
                    ids = meta.get("sent_message_ids") or [part["message_id"] for part in segments if part.get("success") and part.get("message_id")]
                    # 引用回复的消息记录包含对方原话，投递回执中的分段才是角色正文。
                    text_by_id = {part["message_id"]: part["segment"] for part in segments
                                  if part.get("success") and part.get("message_id") and part.get("segment")}
                    sent_at = None
                    delivered = []
                    for part in segments:
                        log_delivery(self.ctx, part)
                    for message_id in ids:
                        try:
                            message = await query(self.ctx, "Messages", filters={
                                "session_id": row["session"], "message_id": message_id}, single_result=True)
                        except (RuntimeError, OSError, TimeoutError) as error:
                            self.ctx.logger.warning("分段消息已送达，使用工具回执核对正文和时间：%s", error)
                            message = None
                        text = text_by_id.get(message_id) or (message or {}).get("processed_plain_text")
                        if text:
                            delivered.append(text)
                        if message and message.get("timestamp") and (sent_at is None or
                                self.time(message["timestamp"], now.tzinfo) < self.time(sent_at, now.tzinfo)):
                            sent_at = message["timestamp"]
                    sent_at = sent_at or result["timestamp"]
                    if delivered:
                        row["sent_text"] = "\n".join(delivered)[:600]
                    row.update(outcome="实际已发送", delivery=f"{self.time(sent_at, now.tzinfo):%H:%M:%S} 已确认投递", sent_at=sent_at)
                    break
                if not data["success"]:
                    failure = data.get("error_message") or "MaiBot 返回发送失败"
            if row["outcome"] == "MaiBot 已受理":
                if query_failed:
                    continue
                if complete and stops:
                    row.update(outcome="Planner 选择沉默", delivery="Planner 已静默结束本轮")
                elif complete and failure:
                    row.update(outcome="发送失败", delivery=failure)
                elif now - datetime.fromisoformat(row["created"]) > timedelta(hours=1):
                    row.update(outcome="未确认结果", delivery="尚无已发送或 stop 的回执")
            if row["outcome"] != "MaiBot 已受理":
                row["finished_at"] = now.isoformat()
                row.pop("greeting_hint", None)
            latest = self.store.get("share_receipt", row["id"])
            if latest["outcome"] == "MaiBot 已受理" and latest["calls"] == row["calls"] and latest != row:
                if row["outcome"] == "MaiBot 已受理":
                    continue
                pending = latest.get("early_replies", [])
                row.pop("early_replies", None)
                replies = [(u, m) for u, m in pending if row.get("sent_at") and
                           self.time(m["at"], now.tzinfo) >= self.time(row["sent_at"], now.tzinfo)]
                if replies:
                    for _, message in replies:
                        self.note_echo(row, message["text"])
                    row.update(observation="分享后收到用户发言", observed_at=replies[-1][1]["at"])
                with self.store.db:
                    self.store.put("share_receipt", row)
                for user, message in replies:
                    if message.get("recognize") and self.config:
                        current = self.incoming.get((row["session"], user), {})
                        if current.get("at") == message["at"]:
                            message = current
                        await self.notice_reaction(row["session"], user, message["text"], now, self.config, message, row["id"])

    async def receive_private(self, session, user, text, now, recognize, *, order=None):
        pending = [r["id"] for r in self.store.all("share_receipt") if r["session"] == session
                   and r.get("expectation") in {"随手分享", "想听回应", "想被安慰"} and r["outcome"] == "MaiBot 已受理"]
        if pending:
            await self.refresh(now, session)
        message = self.receive(session, user, text, now, order=order)
        for key in pending:
            row = self.store.get("share_receipt", key)
            if message and row["outcome"] == "MaiBot 已受理":
                with self.store.db:
                    row.setdefault("early_replies", []).append((user, {**message, "recognize": recognize}))
                    row["early_replies"] = row["early_replies"][-EARLY_REPLY_LIMIT:]
                    self.store.put("share_receipt", row)
        return message

    @staticmethod
    def time(value, zone):
        """MaiBot 的本地回执时间使用角色时区。"""
        at = datetime.fromisoformat(value)
        return at.replace(tzinfo=zone) if at.tzinfo is None else at.astimezone(zone)

    def recent(self, session, now, window=SHARE_CONTEXT_WINDOW):
        return sorted((r for r in self.store.session_receipts(session) if r.get("mode") != "群聊接话" and r.get("sent_at")
                       and timedelta() <= now - self.time(r["sent_at"], now.tzinfo) < window),
                      key=lambda r: self.time(r["sent_at"], now.tzinfo), reverse=True)

    def context(self, session, now, text="", handled=None, *, visits=None, speaker=None):
        rows = self.recent(session, now)
        if visits is not None or speaker is not None:
            rows = [r for r in rows if (visits is None or r.get("experience_id") in visits)
                    and (not r.get("circle_peer") or str(r["circle_peer"]) == str(speaker))]
        # 已登记的原话优先。追问片名时，后发的其他分享不应把那部电影挤出预算。
        medium = next((pattern for pattern in ("电影|影片|片名|观影", "剧名|追剧|看剧|短剧|电视剧", "歌名|专辑|歌曲|听歌", "书名|看书|读书|散文|小说|阅读")
                       if re.search(pattern, text)), None)
        if handled or medium:
            rows.sort(key=lambda r: (r["id"] != handled, not (medium and re.search(medium,
                r.get("share_activity", "") + r.get("topic", "") + r.get("sent_text", "")))))
        return [{"id": r["id"], "topic": r.get("topic", r.get("share_activity", "生活分享")), "sent_at": r["sent_at"],
                 **({"说的是": r["share_subject"]} if r.get("share_subject") else {}),
                 "sent_text": r.get("sent_text", ""), "status": r.get("followup", "waiting"), "response": r.get("response", ""),
                 "observation": r.get("observation", ""), "experience_id": r.get("experience_id", ""),
                 **({"这次的心情": r.get("feeling") or r["expectation"]} if r.get("expectation") else {})}
                for r in rows[:3]]

    def personal_turn(self, session, now, idle):
        """用最近的实际发言确定这次闲聊的由头，同一段等待只判断一次。"""
        chat = self.store.find("runtime", "chat_schedule:" + session) or {}
        rows = self.recent(session, now)
        latest = rows[0] if rows else {}
        last_user = chat.get("received_at")
        unanswered = []
        for row in rows:
            if row.get("observed_at") or row.get("responded_at") or (
                    last_user and self.time(last_user, now.tzinfo) >= self.time(row["sent_at"], now.tzinfo)):
                break
            if row.get("expectation") and now.date() == self.time(row["sent_at"], now.tzinfo).date():
                unanswered.append(row)
        if unanswered:
            first = unanswered[0]
            history = first.get("mood_history", [])
            missed = first.get("feeling") == "有点落空，先做自己的事" and history
            if len(unanswered) >= 2 or (missed and now >= self.time(history[-1]["at"], now.tzinfo)
                                      + timedelta(minutes=self.config.proactive.cooldown_minutes)):
                topic = (first.get("sent_text") or first.get("topic") or "")[:80]
                return "有点想你", first["id"], (
                    f"你分享「{topic}」已经有{(now - self.time(first['sent_at'], now.tzinfo)) // timedelta(minutes=1)}分钟了，"
                    "这段时间对方一直没说话。"
                    "想起对方时有点小失落。结合你们聊过的相处偏好，可以撒个娇或轻轻说句想念。只说自己的感受，给对方留空间。")
            return
        if not idle or not last_user or latest.get("personal") == "问近况":
            return
        if latest and self.time(last_user, now.tzinfo) < self.time(latest["sent_at"], now.tzinfo) and not (
                latest.get("observed_at") or latest.get("responded_at")):
            return
        last = max(self.time(t, now.tzinfo) for t in (last_user, chat.get("sent_at"), latest.get("sent_at")) if t)
        if timedelta(hours=3) <= now - last < SHARE_CONTEXT_WINDOW:
            return "问近况", last.isoformat(), (
                f"上次聊天已经过去{(now - last) // timedelta(hours=1)}小时了，你想知道对方过得怎么样。"
                "只问对方的近况，可以接着对方提过的事问一句。自己的打算留到办完再讲。")

    def waiting_mood(self, session, now):
        """累计适合聊天的检查间隔，一次分享至多记一次落空。"""
        row = next((r for r in self.recent(session, now) if r.get("expectation")), None)
        if not row:
            return
        if row.get("expectation") not in {"想听回应", "想被安慰"} or row.get("feeling") or row.get("observed_at"):
            return
        gap = (now - self.time(row.get("wait_checked", row["sent_at"]), now.tzinfo)).total_seconds()
        if gap <= 0:
            return
        waited = row.get("wait_seconds", 0) + (gap if gap <= 900 else 0)
        with self.store.db:
            row.update(wait_checked=now.isoformat(), wait_seconds=waited)
            if waited >= 3600:
                row["feeling"] = "有点落空，先做自己的事"
                row.setdefault("mood_history", []).append({"at": now.isoformat(), "feeling": row["feeling"]})
            self.store.put("share_receipt", row)
            if waited >= 3600:
                self.engine.affect(-2, 0, f"分享了「{row['topic'][:64]}」，当时挺想听听对方的回应", now, 0, session)

    @staticmethod
    def open_reaction(row):
        past = row.get("reactions", [])
        expectation = row.get("expectation")
        return (expectation in {"想听回应", "想被安慰"} and row.get("followup") != "closed"
                and "安慰" not in past and not (expectation == "想听回应" and "接上话" in past))

    async def notice_reaction(self, session, user, text, now, config, message=None, receipt_id=None):
        text = text.strip()
        message = message or self.incoming.get((session, user))
        if not message or message.get("recorded_receipt") or not text or text.startswith("/") or SHARE_ACKNOWLEDGEMENT.fullmatch(text):
            return
        topics = []
        for row in self.recent(session, self.time(message["at"], now.tzinfo)):
            if (not receipt_id or row["id"] == receipt_id) and self.open_reaction(row):
                topics.append({"id": row["id"], "期待": row["expectation"], "分享原话": (row.get("sent_text") or row["topic"])[:240], "之前聊到": row.get("response", "")[:100]})
                if len(topics) == 3:
                    break
        if not topics:
            return
        prompt = ("判断对方这句私聊是否在回应麦麦之前的分享。输出 JSON，receipt_id 填对应 id，reaction 选在忙、接上话、安慰或无关。"
                  "对方要去忙、明确说回来再聊，选在忙，即使提到了话题名字。具体评论、接着聊或追问分享的内容选接上话。对方在宽慰麦麦选安慰。普通应声、换话题、对方自己想被安慰均填无关。\n"
                  + "想听回应时，暖心的评论也算接上话。安慰用于麦麦想被安慰的分享。"
                  + json.dumps(topics, ensure_ascii=False) + "\n对方说：" + text[:500])
        try:
            async with asyncio.timeout(10):
                result = await _once(self.ctx, self.store, config, "分享判断", prompt, ShareReaction)
        except (RuntimeError, ValueError, OSError) as error:
            self.ctx.logger.warning("这次私聊的分享心情未识别：%s", error)
            return
        if (message.get("text") == text[:600] and result.reaction != "无关"
                and result.receipt_id in {item["id"] for item in topics}):
            self.respond(result.receipt_id, session, user, text, "answered", now, result.reaction, message)

    @staticmethod
    def note_echo(row, text):
        """随手分享里被对方复述的词句只用于话题轮换。"""
        if row.get("expectation") != "随手分享" or SHARE_ACKNOWLEDGEMENT.fullmatch(text):
            return
        original = (row.get("sent_text") or "") + " " + row.get("topic", "")
        if any(part in original for part in topic_terms(text)):
            row["topic_echo"] = True
            if interest := ShareReceipts.interest({"response_text": text}):
                row["topic_interest"] = interest

    def receive(self, session, user, text, now, *, order=None):
        text = text.strip()
        if not text.strip() or text.lstrip().startswith("/"):
            return
        self.incoming = {key: value for key, value in self.incoming.items()
                         if now - datetime.fromisoformat(value["at"]) < timedelta(hours=2)}
        message = {"text": text[:600], "at": now.isoformat()}
        latest = self.incoming.get((session, user), {})
        if order is not None:
            message["order"] = order
        # 等待自然交流回执期间可能又进来一句。前一句仍能安慰麦麦，但不能挤掉新问题。
        if order is None or order >= latest.get("order", order):
            self.incoming[(session, user)] = message
        index = self.store.find("sharing", session)
        if index and index.get("waiting_for_reply"):
            with self.store.db:
                effect = self.store.find("effect", index.pop("waiting_for_reply"))
                if effect and effect["status"] == "active":
                    self.store.put("effect", {**effect, "status": "resolved"})
                self.store.put("sharing", index)
        rows = self.recent(session, now)
        ordinary = next((r for r in rows if r.get("expectation")), None)
        for row in {r["id"]: r for r in rows[:1] + ([ordinary] if ordinary else [])}.values():
            self.note_echo(row, text)
            if not row.get("observed_at") or now >= self.time(row["observed_at"], now.tzinfo):
                row.update(observation="分享后收到用户发言", observed_at=now.isoformat())
            with self.store.db:
                self.store.put("share_receipt", row)
        return message

    def respond(self, receipt_id, session, user, summary, status, now, reaction="", message=None):
        row = self.store.get("share_receipt", receipt_id)
        if row["session"] != session or not row.get("sent_at"):
            raise ValueError("请选择本聊天流实际发出的分享")
        message = message or self.incoming.get((session, user))
        if not message or datetime.fromisoformat(message["at"]) < self.time(row["sent_at"], now.tzinfo):
            raise ValueError("当前用户尚未在这次分享后发言")
        if status not in {"answered", "closed"}:
            raise ValueError("请选择已接话或已聊完")
        # 一句回应只登记一次。随手分享没有心情变化，也要结束这次登记。
        if message.get("recorded_receipt"):
            if message["recorded_receipt"] != receipt_id:
                return {"下一步": "这句已记在对应的分享里了，直接接着聊。"}
            return message["followup_result"]
        delta = 0
        relationship_change = None
        if reaction == "安慰" and row.get("expectation") == "想听回应":
            reaction = "接上话"
        with self.store.db:
            if self.open_reaction(row) and message["at"] != row.get("mood_response_at"):
                reactions = {"在忙": (0, "知道对方在忙，晚点再聊"),
                             "接上话": (2, "对方记得这件事，挺开心"),
                             "安慰": (3, "被安慰到了，心里松快了一些")}
                past = row.get("reactions", [])
                if reaction in reactions and reaction not in past and not (reaction == "在忙" and "接上话" in past):
                    delta, feeling = reactions[reaction]
                    if reaction == "安慰" and "接上话" in past:
                        delta = 1
                    row["mood_response_at"] = message["at"]
                    row.setdefault("reactions", []).append(reaction)
                    if row.get("feeling") == "有点落空，先做自己的事":
                        delta += 2
                    row["feeling"] = feeling
                    if reaction == "在忙":
                        row["busy_at"] = message["at"]
                    message.update(handled_receipt=receipt_id, topic=row["topic"], reaction=reaction)
                    if delta:
                        row.setdefault("mood_history", []).append({"at": message["at"], "feeling": feeling})
                    if reaction == "安慰":
                        event = self.store.find("experience", row.get("experience_id", ""))
                        if event and event.get("plan_id") and event.get("session_id") in ("", session):
                            self.engine.ease_plan_effects(event["plan_id"], now)
                    busy_at = row.get("busy_at") or row.get("responded_at")
                    returned = reaction == "接上话" and "在忙" in past and busy_at and self.time(busy_at, now.tzinfo) < self.time(message["at"], now.tzinfo)
                    if user and not row.get("relationship_reason") and (reaction == "安慰" or returned):
                        reason = ("分享后得到安慰" if reaction == "安慰" else "忙完后回来接着聊") + "：" + row["topic"][:64]
                        row["relationship_reason"] = reason
                        relationship_change = RelationshipChange(trust=1, closeness=1, reason=reason)
            if not row.get("responded_at") or message["at"] >= row["responded_at"]:
                row.update(followup=status, response=summary[:400], response_user=user,
                           response_text=message["text"], responded_at=message["at"])
            self.store.put("share_receipt", row)
            if relationship_change:
                self.engine.relate(session, user, relationship_change, now)
            if delta:
                self.engine.affect(delta, -1 if reaction == "安慰" else 0, f"{feeling}：{summary[:100]}", now, 0, session)
        result = {"topic": row.get("topic", "生活分享"), "status": status, "response": row["response"],
                  "下一步": "这句已记录，直接接着对方的话聊。",
                  **({"心情": row["feeling"]} if row.get("feeling") else {})}
        message.update(recorded_receipt=receipt_id, followup_result=result)
        return result

    def history(self, skips, zone, receipts=None):
        if receipts is None:
            receipts = self.store.all("share_receipt")
        rows = [{"mode": "自然交流", **row} for row in [*skips, *receipts]]
        return sorted(rows, key=lambda row: self.time(row["created"], zone), reverse=True)[:10]

    def sent_times(self, session, zone, rows=None):
        times = []
        for row in self.store.session_receipts(session) if rows is None else rows:
            if row["session"] == session and row.get("mode") != "群聊接话" and not row.get("plan_promise") and row.get("sent_at"):
                times.append(self.time(row["sent_at"], zone))
        return times
