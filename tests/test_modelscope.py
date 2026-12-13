"""魔搭异步任务、角色参考图与失败重试。"""
import asyncio
import base64
import io
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError

import pytest
from test_plugin import plugin
from test_diary_images import PNG
from maiweave.integrations import modelscope


def configure(p, monkeypatch):
    cfg = p.config.diary
    cfg.image_service_enabled = True
    cfg.image_reference_protocol = modelscope.PROTOCOL
    cfg.image_api_key = " test-token "
    cfg.image_model = "example/test"
    p.diary_publisher.images.retry_delay = 0
    monkeypatch.setattr(modelscope.ModelScopeJob, "poll_interval", 0)
    return cfg


@pytest.mark.parametrize("reference", [True, False])
async def test_modelscope_http(plugin, monkeypatch, reference):
    cfg = configure(plugin, monkeypatch)
    cfg.image_character_enabled = cfg.image_character_reference_enabled = reference
    if reference:
        plugin.diary_publisher.images.upload_reference(base64.b64encode(PNG).decode())
    else:
        cfg.image_size = "服务默认"
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers, body))
            self.reply({"task_status": "SUCCEED", "task_id": "task-1"})

        def do_GET(self):
            calls.append((self.path, self.headers, None))
            count = sum(path == self.path for path, _, _ in calls)
            if count == 1:
                self.send_error(503)
            elif self.path == "/picture":
                self.reply(PNG)
            elif count < 4:
                self.reply({"task_status": "RUNNING" if count == 3 else "PENDING"})
            else:
                self.reply({"task_status": "SUCCEED", "output_images": [base + "/picture"],
                            "usage": {"total_tokens": 12}})

        def reply(self, body):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        cfg.image_base_url = base + "/v1/"
        thread = Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        thread.start()
        try:
            await plugin.ui_test_image("自拍" if reference else "物件近景", "窗边")
            await asyncio.gather(*list(plugin.jobs))
        finally:
            server.shutdown()
            thread.join()
    result = await plugin.ui_image_test()
    assert result["status"] == "已生成" and result["attempts"] == 3, result
    paths = [c[0] for c in calls]
    assert paths.count("/v1/images/generations") == 1
    assert paths.count("/v1/tasks/task-1") == 5 and paths.count("/picture") == 2
    for path, headers, body in calls:
        if path == "/picture":
            assert "Authorization" not in headers
            continue
        assert headers["Authorization"] == "Bearer test-token"
        if body:
            assert headers["X-ModelScope-Async-Mode"] == "true"
            assert body["model"] == cfg.image_model and "窗边" in body["prompt"]
            if reference:
                assert body["image_url"].startswith("data:image/png;base64,")
                assert body["size"] == "1024x768"
            else:
                assert "image_url" not in body and "size" not in body
        else:
            assert headers["X-ModelScope-Task-Type"] == "image_generation"
    usage, = plugin.store.all("model_usage")
    assert usage["total_tokens"] == 12 and usage["attempts"] == 3


@pytest.mark.parametrize("category", ["experience_image", "diary_publication"])
async def test_modelscope_uses_shared_image_pipeline(plugin, monkeypatch, category):
    configure(plugin, monkeypatch)
    images = plugin.diary_publisher.images
    paths = []

    def respond(req, timeout):
        paths.append(req.full_url)
        if req.data:
            return io.BytesIO(b'{"task_id":"abc"}')
        if "/tasks/" in req.full_url:
            return io.BytesIO(b'{"task_status":"SUCCEED","output_images":["https://example.org/a.png"]}')
        return io.BytesIO(PNG)

    monkeypatch.setattr(modelscope, "urlopen", respond)
    if category == "experience_image":
        images.put("experience", {"id": "sample", "occurred_at": plugin.now().isoformat(), "details": {}, "session_id": "chat-test"})
    images.put(category, {"id": "sample", "status": "草稿", "content": "茶杯"})
    await images.illustrate(category, "sample", plugin.now(), "茶杯")
    assert len(paths) == 3 and images.editable(category, "sample")["image_status"] == "已生成"


@pytest.mark.parametrize("failure,expected", [
    ("timeout", "未确认"), ("missing", "任务编号"), ("auth", "401"),
    ("failed", "FAILED"), ("empty", "图片地址"), ("cancel", "CANCELLED")])
async def test_modelscope_terminal_errors(plugin, monkeypatch, failure, expected):
    configure(plugin, monkeypatch)
    calls = []

    def respond(req, timeout):
        calls.append(req.get_method())
        if failure == "timeout":
            raise TimeoutError()
        if failure == "auth":
            raise HTTPError(req.full_url, 401, "Unauthorized", {}, None)
        if req.data:
            return io.BytesIO(b"{}" if failure == "missing" else b'{"task_id":"abc"}')
        status = {"failed": "FAILED", "cancel": "CANCELLED", "empty": "SUCCEED"}[failure]
        return io.BytesIO(json.dumps({"task_status": status}).encode())

    monkeypatch.setattr(modelscope, "urlopen", respond)
    await plugin.ui_test_image("物件近景", "茶杯")
    await asyncio.gather(*list(plugin.jobs))
    result = await plugin.ui_image_test()
    assert expected in result["error"] and result["attempts"] == 1
    assert calls.count("POST") == 1


async def test_modelscope_timeout_resumes_poll_and_cancel_stops(plugin, monkeypatch):
    cfg = configure(plugin, monkeypatch)
    paths, progress = [], []

    def queued(req, timeout):
        paths.append(req.full_url)
        return io.BytesIO(b'{"task_id":"same"}' if req.data else b'{"task_status":"PENDING"}')

    monkeypatch.setattr(modelscope, "urlopen", queued)
    job = modelscope.ModelScopeJob(cfg, "窗边", 1024, progress.append)
    job.poll_interval = 5
    with pytest.raises(TimeoutError):
        await job.run(None, 0.1)
    assert paths[0].endswith("/images/generations") and paths[-1].endswith("/tasks/same")
    first = len(progress)
    pending = asyncio.create_task(job.run(None, 180))
    try:
        for _ in range(100):
            if len(progress) > first:
                break
            await asyncio.sleep(0.01)
        assert len(progress) > first and progress[-1] == "魔搭任务排队中"
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert all(path.endswith("/tasks/same") for path in paths[1:])
