"""在共同日程的开始时刻执行约好的工具，按宿主回执报信。"""

import json
import re
from datetime import datetime, timedelta

from ..integrations.host import query, send_details
from ..core.models import ExperienceInput, tool_plan
from ..integrations.share_receipts import failure_reply, short_reply


def search_term(title):
    """从「用 MCP 查健康并催睡」取出工具搜索词「健康」。"""
    subject = re.split(r"(?:mcp|工具)\s*", title, maxsplit=1, flags=re.I)[-1]
    subject = re.split(r"并|然后|，|、", subject, maxsplit=1)[0]
    return re.sub(r"^(?:查询|查看|读取|查一下|查|调用)\s*", "", subject).strip() or title


class ScheduledTools:
    def __init__(self, plugin):
        self.p = plugin
        self.sending = {}
        self.offered = {}

    async def tick(self, now):
        p = self.p
        cfg = p.config.proactive
        if not cfg.enabled or not cfg.daily_limit:
            return
        sessions = set(cfg.session_ids) | {r["session_id"] for r in p.store.all("profile")}
        plans = [r for r in p.store.all("plan") if tool_plan(r) and r["session_id"] in sessions
                 and r["status"] in {"scheduled", "active", "awaiting_confirmation"}
                 and p.engine.time(r["start"]) <= now]
        if plans and not cfg.group_enabled:
            private = await p.living.private_share_sessions()
            plans = [r for r in plans if r["session_id"] in private]
        # 同一聊天的下一场等当前 Planner 收尾，已受理的任务照常核对回执。
        busy = {plan["session_id"] for plan in plans if plan.get("tool_task")}
        for plan in sorted(plans, key=lambda item: p.engine.time(item["start"])):
            if not plan.get("tool_task") and plan["session_id"] in busy:
                continue
            try:
                hold = await p.presence.pause(plan["session_id"], now)
                if hold and hold["status"] == "免打扰":
                    continue
                if await self.process(plan, now):
                    busy.add(plan["session_id"])
            except Exception as error:
                p.ctx.logger.exception("到点办事「%s」失败：%s", plan["title"], error)

    async def process(self, plan, now):
        p = self.p
        cfg = p.config.proactive
        session = plan["session_id"]
        task = plan.get("tool_task")
        if not task:
            if now >= p.engine.time(plan["end"]):
                with p.store.db:
                    p.store.put("plan", {**plan, "status": "blocked", "blocking_reason": "本次日程已经过时，工具未执行"})
                return
            intent = f"{plan['start']} 这一场日程已经开始：{plan['title']}。现在需要这一次的新结果。直接调用对应工具一次；未列出时用 tool_search 搜工具名或关键词。麦织会把这次结果发给对方，拿到结果后用 stop 结束。"
            result = await p.ctx.maisaka.proactive.trigger(session, intent, reason="MaiWeave 到点办事",
                                                        metadata={"maiweave_plan_id": plan["id"]})
            if not result["success"]:
                raise RuntimeError(result.get("error") or "宿主未受理定时工具任务")
            task = result["task_id"]
            with p.store.db:
                p.store.put("plan", {**p.store.get("plan", plan["id"]), "tool_task": task})
                p.living.receipts.accept(task, {"session": session, "record_id": "execution:" + plan["id"],
                    "execution_plan": plan["id"], "notice": True, "topic": plan["title"],
                    "mode": cfg.mode, "plan_promise": True, "thread_id": "", "score": "到点办事",
                    "reason": "按日程执行工具"}, now)
            return task
        row = p.store.find("share_receipt", task)
        if not row or row["outcome"] not in {"MaiBot 已受理", "发送失败"}:
            return
        if row.get("pending_text"):
            text, success, detail, call_id = row["pending_text"], row["tool_success"], row["tool_detail"], row["tool_call"]
        else:
            result = await self.tool_result(row, plan, now)
            if result is None:
                return
            success, detail, call_id = result
            if success:
                text = await short_reply(p.ctx, session,
                    f"约好的事：{plan['title']}。实际结果：{detail}。只说约定要查的那一项和明确要求的提醒。麦织生活状态属于你自己，用第一人称说。省去日程信息和查询过程。", timeout_ms=95000)
                if not text or text.startswith(("{", "[")):
                    success, detail = False, "工具执行成功，结果未能整理成回复"
                    text = "刚才那件事我查过了，结果还没整理好。"
            else:
                text = await failure_reply(p.ctx, session, "刚才答应你的事，我这次没拿到结果。")
        latest = p.store.get("plan", plan["id"])
        if (latest.get("tool_task") != task or latest["status"] not in {"scheduled", "active", "awaiting_confirmation"}
                or not cfg.enabled or not cfg.daily_limit):
            return
        started = datetime.now(now.tzinfo)
        self.sending[session] = text
        try:
            sent = await send_details(p.ctx, text, session)
        except (OSError, RuntimeError) as error:
            sent = {"sent": False, "error": str(error)}
        finally:
            self.sending.pop(session, None)
        finished = datetime.now(now.tzinfo)
        message_id = sent.get("message_id")
        if sent["sent"] and not message_id:
            # 本地聊天室只确认发送成功，按本次发送时间和正文找回消息编号。
            try:
                messages = await p.ctx.message.get_by_time_in_chat(session, str(started.timestamp()),
                    str(finished.timestamp()), limit=20, limit_mode="latest", include_binary_data=False)
                message_id = next((m["message_id"] for m in messages if m.get("platform") == "internal"
                    and m.get("processed_plain_text") == text and m.get("account_id")
                    and str(m["message_info"]["user_info"]["user_id"]) == str(m["account_id"])), None)
            except Exception:
                p.ctx.logger.exception("工具结果已送达，读取本地消息编号失败")
        with p.store.db:
            row.update(finished_at=finished.isoformat(), tool_success=success)
            if not sent["sent"]:
                reason = sent.get("error") or "工具日程报信失败"
                row.update(outcome="发送失败", delivery=reason)
                if row.get("pending_text"):
                    row.pop("pending_text")
                    p.store.put("plan", {**latest, "status": "blocked", "blocking_reason": reason})
                else:
                    row.update(pending_text=text, tool_detail=detail, tool_call=call_id)
                p.store.put("share_receipt", row)
                return
            row.pop("pending_text", None)
            row.update(outcome="实际已发送", delivery="工具执行成功" if success else detail,
                       sent_text=text, sent_at=finished.isoformat(), message_id=message_id)
            p.store.put("share_receipt", row)
            if success:
                p.engine.record_experience(ExperienceInput(summary=plan["title"], occurred_at=now.isoformat(),
                    source="observed", evidence="宿主工具回执 " + call_id, plan_id=plan["id"]), session, now)
            else:
                p.store.put("plan", {**latest, "status": "blocked", "blocking_reason": detail})

    async def tool_result(self, row, plan, now):
        """有业务调用时等它自己的回执，stop 只代表 Planner 结束。"""
        calls = set(row["calls"].values())
        if "tool_search" in calls and not calls.intersection({"stop", "wait"}) and now - self.p.engine.time(row["created"]) < timedelta(minutes=1):
            return None
        for call_id, name in row["calls"].items():
            if name in {"tool_search", "stop", "wait"}:
                continue
            try:
                record = await query(self.p.ctx, "ToolRecord", filters={"session_id": row["session"], "tool_id": call_id}, single_result=True)
            except (RuntimeError, OSError, TimeoutError) as error:
                self.p.ctx.logger.warning("到点办事回执查询失败，下轮继续核对：%s", error)
                return
            if not record or record["tool_name"] != name:
                break
            data = json.loads(record["tool_data"])
            if "mcp" in plan["title"].lower() and data.get("provider_type") != "mcp":
                return False, "本次未取得 MCP 工具的结果", call_id
            if not data["success"]:
                return False, str(data.get("error_message") or "工具调用失败")[:1600], call_id
            content = data.get("content")
            detail = "" if content in (None, [], {}) else str(content).strip()[:1600]
            return bool(detail), detail or "工具返回了空结果", call_id
        else:
            if {"stop", "wait"} & set(row["calls"].values()):
                return False, "没有调用对应工具", ""
        if now - self.p.engine.time(row["created"]) >= timedelta(minutes=5):
            return False, "没有取得对应工具的执行结果", ""
        return None
