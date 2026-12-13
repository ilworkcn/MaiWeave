"""宿主短时故障、工具分页和分享回忆的边界。"""
import asyncio
import io
from datetime import timedelta
from unittest.mock import AsyncMock
from urllib.error import HTTPError

import pytest

from maiweave.integrations import modelscope
from maiweave.interfaces.tool_results import LIMIT, size
from test_books import upload
from test_diary_images import PNG
from test_farewell import prepare, calls
from test_modelscope import configure
from test_plugin import plugin


async def test_farewell_retries_without_ending_sleep_window(plugin):
    now = prepare(plugin)
    await plugin.planner_receipt("private", calls("reply"))
    plugin.ctx.db.get.side_effect = [{"success": False, "error": "数据库忙"}, TimeoutError(), {"tool_name": "reply"}]
    for _ in range(2):
        await plugin.living.refresh_farewell(now)
        assert plugin.living.farewell(now)
    await plugin.living.refresh_farewell(now)
    assert not plugin.living.farewell(now)


async def test_worker_recovers_then_cancels(plugin, monkeypatch):
    done = asyncio.Event()
    async def tick():
        if not done.is_set():
            done.set()
            raise ValueError("本轮故障")
        raise asyncio.CancelledError()
    monkeypatch.setattr(plugin, "tick", tick)
    monkeypatch.setattr("maiweave.plugin.asyncio.sleep", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await plugin.run_life()
    assert done.is_set() and "生活循环" not in plugin.last_errors


async def test_chat_chapters_have_no_gaps(plugin):
    book = await upload(plugin, "".join(f"# 第{i}章\n" + "正文" * 180 + "\n" for i in range(103)))
    indices = []
    for page in range(21):
        result = await plugin.books_tool("chapters", book_id=book["id"], page=page)
        assert size(result) <= LIMIT and result.get("next_page") == (page + 1 if page < 20 else None)
        indices.extend(item["index"] for item in result["items"])
    assert indices == list(range(103))
    assert len((await plugin.ui_book_chapters(book["id"]))["items"]) == 20


async def test_web_read_reassembles_original_from_cache(plugin):
    content = ('一段长文\n"\\' * 2000)[:12000]
    plugin.world.request_web = AsyncMock(return_value={"title": "随笔", "content": content})
    output = ""
    for _ in range(30):
        result = await plugin.world_tool("read", url="https://example.org/article", offset=len(output))
        assert size(result) <= LIMIT and result["content"]
        output += result["content"]
        if "next_offset" not in result:
            break
        assert result["next_offset"] == len(output)
    assert output == content
    plugin.world.request_web.assert_awaited_once()


@pytest.mark.parametrize("status,body,retry", [
    (429, b"rate limit", True), (429, b"insufficient_quota", False),
    (503, b"queue_full", True), (503, b"unavailable", False),
    (503, b'{"task_id":"pending","message":"queue_full"}', False),
    (504, b"timeout", False)])
async def test_modelscope_submission_only_retries_rejection(plugin, monkeypatch, status, body, retry):
    cfg = configure(plugin, monkeypatch)
    cfg.image_retry_count = 1
    requests = []
    def respond(req, timeout):
        requests.append(req.get_method())
        if len(requests) == 1:
            raise HTTPError(req.full_url, status, "test", {}, io.BytesIO(body))
        if req.data:
            return io.BytesIO(b'{"task_id":"job"}')
        if "/tasks/" in req.full_url:
            return io.BytesIO(b'{"task_status":"SUCCEED","output_images":["https://example.org/pic"]}')
        return io.BytesIO(PNG)
    monkeypatch.setattr(modelscope, "urlopen", respond)
    await plugin.ui_test_image("物件近景", "水杯")
    await asyncio.gather(*list(plugin.jobs))
    result = await plugin.ui_image_test()
    assert (result["status"] == "已生成") == retry
    assert requests.count("POST") == (2 if retry else 1)


def test_replayed_moment_back_in_window(plugin):
    now = plugin.now()
    with plugin.store.db:
        for i in range(50):
            plugin.store.put("experience", {"id": str(i), "session_id": "a", "summary": "共同小事",
                "occurred_at": (now - timedelta(days=50-i)).isoformat(), "details": {"共同经历": "u"}})
        plugin.store.put("experience", {**plugin.store.get("experience", "0"), "replayed_at": now.isoformat()})
    assert next(plugin.store.moment_titles("a", "u", False))[0] == "0"
    assert not list(plugin.store.moment_titles("a", "v", False))


async def test_missing_history_skips_greeting(plugin):
    from test_greetings import prepare as greeting_setup
    now = await greeting_setup(plugin)
    plugin.ctx.db.get.return_value = None
    assert await plugin.living.greetings.candidate("a", now, {"kind": "晚安"}) is None


async def test_query_error_leaves_other_tool_sessions_running(plugin):
    from test_scheduled_tools import tool_at
    now = plugin.now()
    first = tool_at(plugin, now)
    service = plugin.scheduled_tools
    await service.tick(now)
    row, = plugin.store.all("share_receipt")
    plugin.store.put("share_receipt", {**row, "calls": {"first": "health"}})
    second = tool_at(plugin, now + timedelta(seconds=1), "用 MCP 查天气")
    plugin.store.put("plan", {**second, "session_id": "private"})
    plugin.config.proactive.session_ids = ["a", "private"]
    plugin.ctx.db.get.side_effect = TimeoutError()
    plugin.ctx.maisaka.proactive.trigger.return_value = {"success": True, "task_id": "next"}
    await service.tick(now + timedelta(seconds=2))
    assert plugin.store.get("plan", first["id"])["tool_task"] == row["id"]
    assert plugin.store.get("plan", second["id"])["tool_task"] == "next"
    plugin.ctx.send.text.assert_not_awaited()
