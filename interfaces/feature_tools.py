"""扩展生活能力的自然语言工具。"""

import asyncio

from maibot_sdk import Tool

from .tool_results import book_page, bounded_tool, web_excerpt
from ..core.models import RoutineInput, ChatArrangement
from ..integrations.life_images import FINISH_IMAGE, SENT_IMAGE, asks_selfie


def parameters(properties, required):
    """将模型定义放到工具参数根层，供嵌套字段的引用使用。"""
    definitions = {name: definition for value in properties.values() for name, definition in value.get("$defs", {}).items()}
    fields = {name: {key: value for key, value in field.items() if key != "$defs"} for name, field in properties.items()}
    result = {"type": "object", "properties": fields, "required": required, "additionalProperties": False}
    if definitions:
        result["$defs"] = definitions
    return result


class FeatureTools:
    @Tool("maiweave_show_life", visibility="visible", timeout_ms=50000, description="给当前聊天发生活图片。对方明确想看画面（如“我想看看你”）时使用。本轮已有候选就选一个 ID 调 send 一次，需要选图时才调 list。普通接话、询问经过和分享文字话题，按聊天内容回复或等待。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "send"]},
        "experience_id": {"type": "string", "description": "要展示的生活经历编号"},
        "framing": {"type": "string", "maxLength": 300, "description": "当前用户希望展示的画面，如单手持机自拍、物件特写、麦麦做饭的样子；沿用当前请求，并填写本轮已明确的麦麦穿着；已有图片继续复用"},
    }, ["action"]))
    @bounded_tool
    async def show_life(self, action: str, experience_id: str = "", framing: str = "", **kwargs):
        self.require_life()
        session = kwargs["stream_id"]
        request_id, request_text = self.life_images.group_photo_requests.get(session, ("", ""))
        if action == "list":
            recent = self.living.receipts.context(session, self.now())
            shared_id = next((r["experience_id"] for r in recent if r["experience_id"]), "")
            request = request_text or self.chat_context.messages.get(session, "") or framing
            if request_id and asks_selfie(request):
                if self.config.diary.image_service_enabled:
                    event = self.life_images.selfie_subject(session, self.now())
                    items = [{"id": event["id"], "summary": event["summary"], "has_image": False, "sent_in_this_chat": False,
                              "action_hint": "按此刻的地点和时间生成自拍"}]
                else:
                    items = []
            else:
                items = self.life_images.candidates(session, framing or request, shared_id, request=request, now=self.now())
            pending = self.life_images.list_receipts.get(session)
            if pending and pending[1] is None:
                self.life_images.list_receipts[session] = (pending[0], tuple(row["id"] for row in items))
            return {"instruction": "本轮选图候选已列出，直接复用。对方明确要图且有对应经历时，用其 ID 调 send 一次；可生成表示现场生图，成品须有已完成的经历依据；同样符合话题时优先选当前聊天没发过的经历。普通聊天、讲述细节或没有合适画面时，用 reply 接话或 wait 结束。",
                    "enabled": self.config.diary.chat_images_enabled and (self.config.diary.image_service_enabled or bool(items)),
                    "generation_enabled": self.config.diary.image_service_enabled, "items": items}
        if action != "send":
            raise ValueError("请选择查询或发送图片")
        event = self.engine.owned("experience", experience_id, session)
        if not self.config.diary.chat_images_enabled:
            raise ValueError("聊天图片已关闭")
        row = self.store.find("experience_image", experience_id) or {}
        key = (session, experience_id)
        if key in self.life_images.pending_requests:
            return {"status": "正在生成，请稍等", "instruction": FINISH_IMAGE}
        cached = self.life_images.reusable(event, row)
        if not cached and not self.config.diary.image_service_enabled:
            raise ValueError("图片生成服务已关闭")
        private = self.life_images.private_requests.get(session)
        instruction = "照片已送达，接话由发图任务处理，本轮用 wait 结束。" if private else SENT_IMAGE
        if private:
            request_id, request_text = private
            self.life_images.turn_notes[session] = (request_id, request_text, "正在准备照片，发完会接着聊。", "发送")
        if cached:
            result = await self.life_images.send(experience_id, session, self.now(), request_id=request_id)
            if private:
                self.start_job("发图后接话", self.life_images.follow_picture(session, request_id, result))
            return {**result, "instruction": instruction}
        done = asyncio.Event()
        delivery = {}

        def delivered(result):
            delivery.update(result)
            done.set()

        async def generate_and_send():
            try:
                await self.life_images.requested(experience_id, session, self.now(),
                    framing=framing or request_text, request_id=request_id, delivered=delivered)
            finally:
                done.set()
        job = self.start_job("生成生活图片，完成后发送到当前聊天", generate_and_send())
        self.life_images.pending_requests.add(key)
        try:
            await asyncio.wait_for(done.wait(), self.life_images.short_wait)
        except TimeoutError:
            return {**job, "instruction": FINISH_IMAGE}
        if delivery:
            return {**job, **delivery, "instruction": instruction}
        return {**job, "status": "失败", "instruction": "本次发图已结束，失败提示已由发图流程处理。本轮用 wait 结束。"}

    @Tool("maiweave_chat_arrangement", description="保存聊天中已确定的角色本人临时安排，如调休、请假。填写适用时间、原话依据，调休blocked_kinds填work；更新同一事项传record_id，取消限制时填空blocked_kinds。cancel_plan_ids用于取消已有日程；plan_updates按plan_id和patch改期，沿用日程与出行逻辑。用户自己的作息使用maiweave_person_state。成功后再向用户确认安排。", parameters=parameters({"arrangement": ChatArrangement.model_json_schema()}, ["arrangement"]))
    @bounded_tool
    async def chat_arrangement(self, arrangement: dict, **kwargs):
        self.require_life()
        return self.chat_schedule.save(ChatArrangement.model_validate(arrangement), kwargs["stream_id"], kwargs.get("user_id", ""), self.now())

    @Tool("maiweave_books", description="list按page分页查看书目，notes按book_id与page查询已读笔记；page从0开始。select选择下次读物；switch立即换读并沿用剩余时间，chapters每页5章，有next_page时可继续翻页，seek从chapter指定的章节读起，skip跳过当前章；chapter从0开始。用户要求换书或跳章时调用对应操作。schedule安排阅读日程，location可指定已有地点，start留空时先出行再阅读。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "notes", "select", "schedule", "switch", "chapters", "seek", "skip"]}, "book_id": {"type": "string"},
        "location": {"type": "string", "description": "阅读地点名称，留空使用当前地点"},
        "chapter": {"type": "integer", "minimum": 0},
        "start": {"type": "string"}, "minutes": {"type": "integer", "enum": [15,30,45,60]}, "page": {"type": "integer"},
    }, ["action"]))
    @bounded_tool
    async def books_tool(self, action: str, book_id: str = "", start: str = "", minutes: int = 30, page: int = 0, location: str = "", chapter: int = 0, **kwargs):
        self.require_life()
        page = max(0, page)
        if action == "list":
            books = [b for b in self.store.all("book") if not b.get("archived")]
            keys = ("id", "title", "author", "status", "chapter", "chapter_count")
            items = [{k: b[k][:100] if isinstance(b[k], str) else b[k] for k in keys}
                     for b in books[page * 5:(page + 1) * 5]]
            return book_page({"total_books": len(books), "page": page, "books": items}, 5, key="books")
        if action == "notes":
            rows = [n for n in self.store.all("book_note") if n["status"] == "已完成" and (not book_id or n["book_id"] == book_id)]
            rows.sort(key=lambda n: n["finished_at"], reverse=True)
            keys = ("book_id", "book_title", "chapter_title", "summary", "thoughts", "quote", "question")
            items = [{k: n[k][:500] for k in keys} for n in rows[page * 2:(page + 1) * 2]]
            return book_page({"total": len(rows), "page": page, "items": items}, 2)
        if action == "chapters":
            return book_page(self.books.chapters(book_id, page, page_size=5), 5)
        if action in {"switch", "seek", "skip"}:
            return self.books.navigate(action, book_id, chapter, self.spatial, self.now(), kwargs["stream_id"], kwargs.get("user_id", ""))
        if action == "select":
            return self.books.select(book_id)
        if action == "schedule":
            return self.books.schedule(book_id, start, minutes, self.spatial, self.now(), kwargs["stream_id"], kwargs.get("user_id", ""), location=location)
        raise ValueError("未知书架操作")

    @Tool("maiweave_continuity", description="管理生活接续。status 查看偏好和持续事项；reflect 为已完成活动生成或重试具体结果；outline/revise_goal 分解或调整目标阶段；replan 根据临时事件重排可变动安排；save_thread 保存用户提到的起床、面试等值得到时关心的事情，填写 due_at 和具体 context；约好明早八点发早餐照片，用 save_thread 填 agreed_time=true、photo_subject=早餐；先用 status 查询已有事项，改时间时传原 record_id，取消或提前说结果时用 resolve_thread 结束原事项。用户作息同时用 maiweave_person_state 保存近况结束时间。", parameters=parameters({
        "action": {"type": "string", "enum": ["status", "reflect", "outline", "revise_goal", "replan", "save_thread", "resolve_thread"]},
        "record_id": {"type": "string"}, "title": {"type": "string"}, "context": {"type": "string"},
        "photo_subject": {"type": "string", "description": "约好到点发照片时填照片主体，如早餐、毛线兔；只聊这件事时留空"},
        "agreed_time": {"type": "boolean", "description": "用户明确约定在具体时刻联系时填 true；估计时间或普通关心填 false"},
        "due_at": {"type": "string", "description": "带时区的跟进时间；用户只说下午时可采用当天15点，并在 context 说明这是估计的关心时间"}, "expires_at": {"type": "string", "description": "跟进截止时间，省略时为跟进时间后24小时"}, "reason": {"type": "string"}, "unavailable_until": {"type": "string"},
    }, ["action"]))
    @bounded_tool
    async def continuity_tool(self, action: str, record_id: str = "", title: str = "", context: str = "", due_at: str = "",
                              reason: str = "", unavailable_until: str = "", expires_at: str = "", agreed_time: bool = False, photo_subject: str = "", **kwargs):
        self.require_life()
        session, now = kwargs["stream_id"], self.now()
        if action == "status":
            return self.continuity.context(session, now)
        if action == "reflect":
            self.engine.owned("plan", record_id, session)
            return await self.continuity.reflect(record_id, now)
        if action in {"outline", "revise_goal"}:
            self.engine.owned("goal", record_id, session)
            return await self.continuity.outline(record_id, now, revise=action == "revise_goal")
        if action == "replan":
            if not reason.strip() or not unavailable_until:
                raise ValueError("临时调整需说明具体原因和结束时间")
            until = self.engine.time(unavailable_until)
            affected = [p for p in self.store.all("plan") if p["status"] in {"scheduled", "active"}
                        and self.engine.time(p["start"]) < until and self.engine.time(p["end"]) > now]
            self.living.check_influence(session, kwargs.get("user_id", ""), affected)
            return self.living.adjust(now, reason, unavailable_until)
        if action == "save_thread":
            return self.continuity.save_thread(title, context, session, due_at, now, record_id, expires_at=expires_at, agreed_time=agreed_time, photo_subject=photo_subject)
        if action == "resolve_thread":
            return self.continuity.resolve_thread(record_id, session, now)
        raise ValueError("未知生活接续操作")

    @Tool("maiweave_world", description="查询真实天气和外部资料。status 查看已有数据；weather 刷新天气；search 使用 MaiBot 联网搜索；read 读取网页，返回 next_offset 时可用原 url 和该 offset 续读。外部资料带有来源与采集时间，供了解环境和讨论话题使用；工具操作按当前对话的需求执行。", parameters=parameters({
        "action": {"type": "string", "enum": ["status", "weather", "search", "read"]},
        "query": {"type": "string"}, "url": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
    }, ["action"]))
    @bounded_tool
    async def world_tool(self, action: str, query: str = "", url: str = "", offset: int = 0, **kwargs):
        self.require_life()
        if action == "status":
            return {**self.world.context(self.now()), "discoveries": self.world.discoveries(kwargs.get("stream_id", ""), query)}
        if action == "weather":
            return await self.world.weather(self.now())
        if action == "search":
            return await self.world.search(query, self.now())
        if action == "read":
            return web_excerpt(await self.world.read(url, self.now()), offset)
        raise ValueError("未知外部世界操作")

    @Tool("maiweave_routine", description="管理每天、每周或每月的重复日程。save 提供完整规则；rule_id 为空表示创建，否则修改整条规则。skip 跳过指定日期，cancel 停止今后重复。周一为0，周日为6。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "save", "skip", "cancel"]},
        "routine": RoutineInput.model_json_schema(), "rule_id": {"type": "string"}, "on_date": {"type": "string"},
    }, ["action"]))
    @bounded_tool
    async def routine_tool(self, action: str, routine: dict | None = None, rule_id: str = "", on_date: str = "", **kwargs):
        self.require_life()
        session, now = kwargs["stream_id"], self.now()
        self.engine.advance(now)
        if action == "list":
            return [r for r in self.store.all("routine") if self.engine.visible(r, session)]
        if action == "save":
            result = self.rhythm.save(RoutineInput.model_validate(routine or {}), session, now, rule_id, user_id=kwargs.get("user_id", ""))
            self.rhythm.materialize(now)
            return {"rule": result, "issues": [i for i in self.store.all("routine_issue") if i["routine_id"] == result["id"]]}
        if action == "skip":
            return self.rhythm.skip(rule_id, on_date, session, now)
        if action == "cancel":
            return self.rhythm.cancel(rule_id, session, now)
        raise ValueError("未知重复日程操作")

    @Tool("maiweave_space", description="查询角色虚拟地图和路线，开始出行，添加地点或连接路线。路线为双向、耗时按分钟；移动进度按路线耗时更新。map 查看已登记地点，可用 name 筛选，route 查看耗时，move 出发。", parameters=parameters({
        "action": {"type": "string", "enum": ["map", "route", "move", "save_place", "save_route"]},
        "origin": {"type": "string"}, "destination": {"type": "string"}, "name": {"type": "string"},
        "description": {"type": "string"}, "outdoor": {"type": "boolean"},
        "minutes": {"type": "integer", "minimum": 1}, "mode": {"type": "string"},
        "fare": {"type": "integer", "minimum": 0, "description": "单程车费，知道票价时填写，免费填0"},
    }, ["action"]))
    @bounded_tool
    async def space_tool(self, action: str, origin: str = "", destination: str = "", name: str = "", description: str = "",
                         outdoor: bool = False, minutes: int = 1, mode: str = "步行", fare: int | None = None, **kwargs):
        self.require_life()
        self.engine.advance(self.now())
        if action == "map":
            data = self.life_map(self.engine.plans(kwargs["stream_id"]))
            places = [p["name"] for p in data["places"] if name in p["name"]]
            return {"location": data["location"], "journey": data["journey"], "places": places,
                    "地点总数": len(places), "next_stop": data["next_stop"]}
        if action == "route":
            return self.spatial.route(origin or self.engine.state()["location"], destination)
        if action == "move":
            return self.spatial.move(destination, kwargs["stream_id"], self.now())
        if action == "save_place":
            return self.spatial.save_place(name, outdoor, description)
        if action == "save_route":
            return self.spatial.save_route(origin, destination, minutes, mode, fare)
        raise ValueError("未知地点操作")

    @Tool("maiweave_dream", description="回忆已经保存的梦境，或为一段已完成睡眠生成梦境。梦境保存在独立档案中，回忆时以梦境视角讲述。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "generate"]}, "plan_id": {"type": "string"},
    }, ["action"]))
    @bounded_tool
    async def dream_tool(self, action: str, plan_id: str = "", **kwargs):
        self.require_life()
        if action == "list":
            return [d for d in self.store.all("dream") if self.engine.visible(d, kwargs["stream_id"])][-5:]
        if action == "generate":
            self.engine.owned("plan", plan_id, kwargs["stream_id"])
            return await self.dreams.generate(plan_id, self.now())
        raise ValueError("未知梦境操作")

    @Tool("maiweave_habits", description="查询从已完成活动学到的习惯，立即学习，或启用、忽略一条习惯。每条习惯关联已完成活动的记录。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "learn", "enable", "disable"]}, "habit_id": {"type": "string"},
    }, ["action"]))
    @bounded_tool
    async def habits_tool(self, action: str, habit_id: str = "", **kwargs):
        self.require_life()
        if action == "learn":
            self.rhythm.learn(self.now())
        if action in {"learn", "list"}:
            return [h for h in self.store.all("habit") if self.engine.visible(h, kwargs["stream_id"])]
        if action in {"enable", "disable"}:
            return self.rhythm.toggle(habit_id, action == "enable", kwargs["stream_id"])
        raise ValueError("未知习惯操作")
