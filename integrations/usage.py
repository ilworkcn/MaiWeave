"""记录生活模型调用，汇总用量和耗时。"""

import asyncio
import json
import re
from datetime import datetime, timedelta
from time import perf_counter
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from ..config import MODEL_FEATURES

JSON_START = re.compile(r'\{|\[(?=\s*(?:[\[{"\]\d-]|true\b|false\b|null\b))')


def _structured_result(text, model):
    try:
        return model.model_validate_json(text)
    except ValidationError as error:
        if error.errors()[0]["type"] != "json_invalid":
            raise

    # 标准解码器确定完整值的结尾，正文里的括号和引号按 JSON 字符串处理。
    # 模型有时会在说明里举例，标明的代码块才是它提交的结果。
    fence = re.search(r'^[ \t]*```(?:json\b)?\s*(?=[{\[])', text, re.IGNORECASE | re.MULTILINE)
    start = JSON_START.search(text, fence.end() if fence else 0)
    if not start:
        raise ValueError("未找到完整的 JSON 结果")
    _, end = json.JSONDecoder().raw_decode(text, start.start())
    tail = text[end:].lstrip()
    if tail.startswith(("}", "]", ",")) or JSON_START.search(tail):
        raise ValueError("请返回一个完整的 JSON 结果")
    return model.model_validate_json(text[start.start():end])


async def _once(ctx, store, config, feature, prompt, model=None, validate=None):
    key = MODEL_FEATURES.get(feature)
    selected = getattr(config.models, key) if key else "跟随默认"
    task = config.life.model_task if selected == "跟随默认" else selected
    started = perf_counter()
    record = {"id": uuid4().hex, "at": datetime.now(ZoneInfo(config.life.timezone)).isoformat(),
              "feature": feature, "task": task, "model": "", "status": "失败", "error": "",
              "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
              "prompt_cache_hit_tokens": None}
    try:
        result = await asyncio.wait_for(ctx.llm.generate(prompt, task_name=task, timeout_ms=95000), timeout=90)
        record["model"] = result.get("model") or result.get("model_name", "")
        for key in ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens"):
            record[key] = result.get(key)
        if result["success"] and result.get("response") and not any(
                record[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens"):
                record[key] = None
        if not result["success"]:
            raise RuntimeError(result.get("error") or "模型请求失败")
        if model:
            record["status"] = "结果解析失败"
        text = result.get("response")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("模型返回了空内容")
        if model is None:
            record["status"] = "成功"
            return result
        value = _structured_result(text.strip(), model)
        if validate:
            if feature == "自主活动":
                record["status"] = "活动条件不符"
            validate(value)
        record["status"] = "成功"
        return value
    except ValidationError as error:
        details = error.errors(include_input=False, include_url=False)
        hints = {
            "groceries": "买菜填能做几餐的正整数，食材名写进 title，没买菜就省略",
            "food": "按本次吃饭和备餐选项填对应的中文类型，菜名写进 title，其他活动省略",
            "cost": "花费用非负整数表示，没有支出时省略",
        } if feature == "自主活动" else {}
        messages = []
        for item in details:
            field = ".".join(map(str, item["loc"])) or "结果"
            messages.append(f"{field}：{hints.get(field, item['msg'])}")
        record["error"] = "；".join(messages)
        raise ValueError(record["error"]) from error
    except (Exception, asyncio.CancelledError) as error:
        record["error"] = str(error) or ("模型请求已取消" if isinstance(error, asyncio.CancelledError) else "模型请求超时" if isinstance(error, TimeoutError) else type(error).__name__)
        raise
    finally:
        record["seconds"] = round(perf_counter() - started, 3)
        with store.db:
            store.put("model_usage", record)


async def generate(ctx, store, config, feature, prompt, model=None, validate=None, *, max_chars=0):
    original_prompt = prompt
    for attempt in range(3):
        try:
            return await _once(ctx, store, config, feature, prompt, model, validate)
        except (TimeoutError, ConnectionError, OSError, RuntimeError, ValueError) as error:
            if attempt == 2:
                raise
            ctx.logger.warning("%s第%s次调用失败，将重试：%s", feature, attempt + 1, error)
            if isinstance(error, ValueError):
                correction = ("\n只输出一个符合要求的 JSON 值，省略说明和代码块。请修正：" if model else "\n请重新输出：") + str(error)
                if max_chars:
                    correction = correction[:min(300, max_chars)]
                    prompt = original_prompt[:max_chars - len(correction)] + correction
                else:
                    prompt = original_prompt + correction
            await asyncio.sleep(2 ** attempt)


def summary(store, now, days=7, feature=""):
    if days not in {1, 7, 30}:
        raise ValueError("请选择今天、近 7 天或近 30 天")
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    rows = [r for r in store.all("model_usage") if start <= datetime.fromisoformat(r["at"]) <= now
            and (not feature or r["feature"] == feature)]

    # 已有记录中的全零成功调用来自未提供用量的模型服务。
    rows = [{**r, "total_tokens": None} if r["status"] == "成功" and not any(
        r.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")) else r for r in rows]

    def totals(items):
        known = [r for r in items if r["total_tokens"] is not None]
        return {"calls": len(items), "known_calls": len(known), "missing_calls": len(items) - len(known),
                "input": sum(r["prompt_tokens"] or 0 for r in items),
                "output": sum(r["completion_tokens"] or 0 for r in items),
                "total": sum(r["total_tokens"] for r in known),
                "cached": sum(r["prompt_cache_hit_tokens"] or 0 for r in items),
                "success_rate": round(100 * sum(r["status"] == "成功" for r in items) / len(items), 1) if items else 0,
                "seconds": round(sum(r["seconds"] for r in items) / len(items), 2) if items else 0}

    features = [{"feature": name, **totals([r for r in rows if r["feature"] == name])} for name in sorted({r["feature"] for r in rows})]
    daily = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).date().isoformat()
        daily.append({"day": day, **totals([r for r in rows if r["at"][:10] == day])})
    recent = [{**r, "at": r["at"].replace("T", " ")[:19],
               "usage_label": str(r["total_tokens"]) if r["total_tokens"] is not None else "用量未返回"}
              for r in sorted(rows, key=lambda r: r["at"], reverse=True)[:100]]
    return {"totals": totals(rows), "features": features, "daily": daily, "recent": recent}
