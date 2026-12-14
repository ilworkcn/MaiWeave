"""资料修改先核对已有记录，冲突由用户决定。"""

import json
from uuid import uuid4
from typing import Literal
from pydantic import BaseModel, field_validator
from ..integrations.usage import generate
from . import relationships


class Assessment(BaseModel):
    conflicts: list[str]
    confirmed: bool = False
    relationship: Literal["普通关系", "朋友", "好友", "家人", "恋人", "伴侣", "前任"] = "普通关系"
    level: Literal[0, 1, 2, 3] = 0
    reason: str = ""

    @field_validator("conflicts", mode="before")
    @classmethod
    def conflict_texts(cls, value):
        """把模型返回的分类冲突说明转成界面使用的文字。"""
        if isinstance(value, list):
            return [f"{item['type']}：{item['text']}" if isinstance(item, dict) and isinstance(item.get("type"), str)
                    and isinstance(item.get("text"), str) else item for item in value]
        return value


class Reviews:
    def __init__(self, plugin):
        self.plugin = plugin
        # 热重载会停止核对任务，结束旧进度并提示用户重新提交。
        with plugin.store.db:
            for record in plugin.store.all("review"):
                if record["status"] == "检查中":
                    record.update(status="失败", error="插件已重新加载，本次核对已中断，请重新提交。")
                    plugin.store.put("review", record)
                elif record["status"] in {"待写入", "写入中"}:
                    record.update(status="失败", error="写入流程随上次运行结束，请先核对已保存的内容。")
                    plugin.store.put("review", record)

    async def tick(self, now):
        await relationships.tick(self.plugin, now)

    def create(self, action, payload, session=""):
        if action not in {"recheck", "profile", "anniversary", "delete_profile", "delete_anniversary", "edit_person", "sync"}:
            raise ValueError("请选择资料、纪念日、人物画像或经历同步操作")
        record = {"id": uuid4().hex, "action": action, "payload": payload, "session_id": session,
                  "status": "检查中", "phase": "正在读取经历与相关原生记忆…" if action == "sync" else "正在读取已有资料与原生画像…", "conflicts": [], "error": "", "created_at": self.plugin.now().isoformat()}
        with self.plugin.store.db:
            self.plugin.store.put("review", record)
        return record

    async def submit(self, action, payload, session=""):
        record = self.create(action, payload, session)
        await self.check(record["id"])
        return self.plugin.store.get("review", record["id"])

    async def check(self, record_id):
        p = self.plugin
        record = p.store.get("review", record_id)
        payload = record["payload"]
        try:
            profile_id = payload.get("profile_id", "")
            if record["action"] == "recheck":
                result = await relationships.recheck(p, p.store.get("profile", profile_id), p.now(), force=True)
                record.update(status="已保存", result=result)
                with p.store.db:
                    p.store.put("review", record)
                return
            if payload.get("anniversary_id"):
                profile_id = p.store.get("anniversary", payload["anniversary_id"])["profile_id"]
            profile = p.store.get("profile", profile_id) if profile_id else {}
            person_id = payload.get("person_id") or profile.get("person_id", "")
            if not profile and person_id:
                profile = next((row for row in p.store.all("profile") if row.get("person_id") == person_id
                                and row["session_id"] == payload.get("session_id", record["session_id"])), {})
            identity = payload.get("profile_seed") or profile or payload
            if not person_id and identity.get("user_id") and p.config.memory.enabled:
                streams = await p.ctx.chat.get_all_streams(platform="all_platforms")
                stream = next(row for row in streams if row["stream_id"] == identity.get("session_id", record["session_id"]))
                candidate = await p.ctx.person.get_id(platform=stream["platform"], user_id=identity["user_id"])
                people = await p.memory.people(person_id=candidate)
                if people["items"]:
                    person_id = candidate
                    identity["person_id"] = candidate
                    if record["action"] == "profile":
                        payload["person_id"] = candidate
            native = await p.ui_memory_person(person_id) if person_id else {}
            if record["action"] == "profile":
                payload["name"] = native.get("name") or payload.get("name") or profile.get("name", "")
                if payload.get("intimacy_mode", "auto") == "auto":
                    payload.pop("intimacy", None)
                    payload.pop("relationship", None)
            related_ids = {row["id"] for row in p.store.all("profile") if row["id"] == profile_id or (person_id and row.get("person_id") == person_id)}
            dates = [d for d in p.store.all("anniversary") if d["profile_id"] in related_ids]
            if record["action"] == "sync":
                event = p.store.get("experience", payload["experience_id"])
                native = await p.memory.query(event["summary"], event["session_id"])
                if event["memory_id"]:
                    current = await p.memory.fact(event["memory_id"])
                    if "claim" in current and current["claim"] is None:
                        raise ValueError("原生事实已不存在，请重新核对")
                    native = {"相关记忆": native, "当前事实": current}
                record["proposed"] = event
                payload = event
            record["person_id"] = person_id
            record["existing"] = {"人物": profile, "纪念日": dates, "原生记忆": native}
            assessment_existing = dict(record["existing"])
            assessed_profile = {key: value for key, value in profile.items() if key not in {"relationship_reason", "review_state"}}
            if payload.get("intimacy_mode", profile.get("intimacy_mode", "auto")) == "auto":
                for key in ("relationship", "intimacy"):
                    assessed_profile.pop(key, None)
            assessment_existing["人物"] = assessed_profile
            participants = {}
            if record["action"] != "sync":
                bot = await p.ctx.config.get("bot")
                participants = {"机器人": {"昵称": bot.get("nickname", ""), "别名": bot.get("alias_names", [])},
                                "档案对象": {"姓名": native.get("name") or identity.get("name", ""), "person_id": person_id}}
            if (person_id and p.config.memory.enabled and record["action"] in {"profile", "anniversary", "edit_person"}
                    and payload.get("intimacy_mode", profile.get("intimacy_mode", "auto")) == "auto"):
                if record["action"] == "edit_person":
                    native = dict(native, override_text=payload["text"])
                info, state = await relationships.evidence(p, profile, native, bot, p.now())
                assessment_existing["关系依据"] = info["生效事实（按相关度排列）"]
                record["review_state"] = state
            scope = {"delete_profile": "删除范围是本插件指定个人资料及其关联生日、纪念日；原生人物画像与记忆继续保留。",
                     "delete_anniversary": "删除范围是指定的一条生日或纪念日；个人资料与原生记忆继续保留。"}.get(record["action"], "")
            prompt = (
                "核对拟写入的个人资料、日期或原生记忆与已有记录是否矛盾。输出 JSON：conflicts（具体冲突说明数组，兼容的补充填空数组）、"
                "conflicts 的每项是字符串，例如[\"生日与已有记录不同\"]。"
                "relationship 从普通关系、朋友、好友、家人、恋人、伴侣、前任中选一项，表示关系身份；"
                "level（0普通、1熟悉、2亲近、3亲密）表示亲密程度，reason 为判断依据。"
                "判断的是机器人与档案对象之间的关系；机器人昵称和别名指向同一角色，档案对象对应所选人物画像。"
                "intimacy_mode 为 auto 时，从原生画像与相处事实重新评估关系和等级；manual 时沿用用户设置。新增档案的姓名沿用所选画像。"
                "比较同一人物、同一事件的日期、身份和事实。明确改正已有值也列出差异，交由用户确认。"
                "区分公历农历、不同纪念日、转述和用户自己的信息。关系结合主体、时间和语境理解，"
                "有明确关系变更证据时填 confirmed=true，否则填 false。删除有内容的记录时列出将删除的内容。"
                f"{relationships.GUIDE}双方身份：{json.dumps(participants, ensure_ascii=False)}；操作：{record['action']}；操作范围：{scope}；已有：{json.dumps(assessment_existing, ensure_ascii=False)}；新内容：{json.dumps(payload, ensure_ascii=False)}"
            )
            record["phase"] = "模型正在核对经历与原生记忆是否冲突…" if record["action"] == "sync" else "模型正在核对资料冲突与亲密关系…"
            with p.store.db:
                p.store.put("review", record)
            result = await generate(p.ctx, p.store, p.config, "资料核对", prompt, Assessment)
            if record.get("review_state") and (not result.confirmed or result.conflicts):
                state["uncertain"] = True
            if (record.get("review_state") and profile.get("intimacy_mode", "auto") == "auto"
                    and profile.get("person_id") == person_id
                    and profile.get("relationship") in {"恋人", "伴侣"} and result.relationship == "普通关系"
                    and not result.confirmed and record["action"] != "edit_person"):
                result.relationship = profile["relationship"]
                result.level = profile.get("intimacy", 3)
                result.reason = profile.get("relationship_reason", "保留上次已确认的关系")
                state["note"] = state.get("note", "") + "未确认关系解除，保留上次判断。"
            record.update(conflicts=result.conflicts, relationship=result.relationship, level=result.level, reason=result.reason,
                          status="待确认" if result.conflicts else "待写入")
            with p.store.db:
                p.store.put("review", record)
            if not result.conflicts:
                await self.apply(record)
        except Exception as error:
            record.update(status="失败", error=str(error))
            with p.store.db:
                p.store.put("review", record)
            raise

    async def decide(self, record_id, accept):
        record = self.plugin.store.get("review", record_id)
        if record["status"] != "待确认":
            raise ValueError("请选择等待确认的修改")
        if accept:
            record["forced"] = True
            await self.apply(record)
        else:
            record["status"] = "已取消"
            with self.plugin.store.db:
                self.plugin.store.put("review", record)
        return record

    async def apply(self, record):
        p, args = self.plugin, dict(record["payload"])
        action = record["action"]
        record["status"] = "写入中"
        with p.store.db:
            p.store.put("review", record)
        try:
            methods = {"profile": p.ui_save_profile, "anniversary": p.ui_save_anniversary,
                       "delete_profile": p.ui_delete_profile, "delete_anniversary": p.ui_delete_anniversary,
                       "edit_person": p.ui_edit_memory_person}
            if action == "sync":
                current = p.store.get("experience", args["experience_id"])
                if current["revision"] != record["proposed"]["revision"]:
                    record.pop("forced", None)
                    with p.store.db:
                        p.store.put("review", record)
                    await self.check(record["id"])
                    record.update(p.store.get("review", record["id"]))
                    return
                result = await p.apply_memory_sync(current)
            else:
                seed = args.pop("profile_seed", None)
                if seed:
                    profile = await p.ui_save_profile(**seed, intimacy=record["level"], relationship=record["relationship"])
                    args["profile_id"] = profile["id"]
                result = await methods[action](**args)
            relation_mode = args.get("intimacy_mode", record["existing"]["人物"].get("intimacy_mode", "auto"))
            if action == "edit_person" or (action in {"profile", "anniversary"} and relation_mode == "auto"):
                with p.store.db:
                    for profile in p.store.all("profile"):
                        saved = action == "profile" and profile["id"] == result["id"]
                        linked = saved or (record["person_id"] and profile.get("person_id") == record["person_id"]) or profile["id"] == args.get("profile_id")
                        if linked and profile.get("intimacy_mode", "auto") == "auto":
                            if record["person_id"]:
                                profile["person_id"] = record["person_id"]
                            previous = record["existing"]["人物"] if saved else dict(profile)
                            if saved and previous.get("person_id") != profile.get("person_id"):
                                previous = {}
                            relationships.save_result(p, profile, record, record.get("review_state"), previous)
                            if saved:
                                result = profile
            record.update(status="已保存", result=result)
        except Exception as error:
            record.update(status="失败", error=str(error))
            raise
        finally:
            with p.store.db:
                p.store.put("review", record)
