"""宿主查询与平台送达回执。"""


async def query(ctx, model, **kwargs):
    """宿主查询失败要保留待办，只有成功查询才能判断记录是否存在。"""
    result = await ctx.db.get(model, **kwargs)
    if isinstance(result, dict) and result.get("success") is False and "error" in result:
        raise RuntimeError(f"查询 {model} 失败：{result['error']}")
    return result


def log_delivery(ctx, result):
    """平台已经收件，后续步骤异常只作诊断。"""
    errors = result.get("post_delivery_errors")
    if errors and (result.get("sent") or result.get("success")):
        ctx.logger.warning("消息已送达，后续处理异常：%s", errors)


async def send_details(ctx, content, session, *, image=False):
    method = ctx.send.image if image else ctx.send.text
    result = await method(content, session, return_details=True, storage_message=True, sync_to_maisaka_history=True)
    log_delivery(ctx, result)
    return result
