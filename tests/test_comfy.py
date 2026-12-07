"""ComfyUI 工作流上传、队列重试和参考图。"""
import asyncio
import base64
import io
import json
from urllib.error import URLError

import pytest
from test_plugin import plugin
from test_diary_images import PNG
from maiweave.integrations import comfy


@pytest.mark.parametrize("reference", [False, True])
async def test_comfy_queue(plugin, monkeypatch, reference):
    p = plugin
    cfg = p.config.diary
    cfg.image_reference_protocol = comfy.PROTOCOL
    cfg.image_service_enabled = True
    cfg.image_api_key = "   "
    cfg.image_model = ""
    cfg.image_character_enabled = cfg.image_character_reference_enabled = reference
    images = p.diary_publisher.images
    images.retry_delay = 0
    fields = {"text": "{{prompt}}", "width": "{{width}}", "height": "{{height}}",
              "noise": "{{seed}}", "negative": "{{negative_prompt}}"}
    if reference:
        images.upload_reference(base64.b64encode(PNG).decode())
        fields["image"] = "{{reference_image}}"
    kind = "reference" if reference else "text"
    graph = {"1": {"class_type": "Example", "inputs": fields}}
    await p.ui_character_image_action("workflow_" + kind, json.dumps(graph))
    assert (await p.ui_character_image())["workflows"][kind] == 1
    paths = []

    def respond(req, timeout):
        path = req.full_url.split("/v1")[-1]
        paths.append(path)
        assert not req.has_header("Authorization")
        if path == "/upload/image":
            assert b"image/png" in req.data
            data = {"name": "avatar.png", "subfolder": "input"}
        elif path == "/prompt":
            inputs = json.loads(req.data)["prompt"]["1"]["inputs"]
            assert "窗边" in inputs["text"] and isinstance(inputs["noise"], int)
            assert inputs["width"] == 1024 and inputs["height"] == 768
            assert inputs["negative"] == cfg.image_negative_prompt
            if reference:
                assert inputs["image"] == "input/avatar.png"
            data = {"prompt_id": "abc"}
        elif path == "/history/abc":
            if paths.count(path) == 1:
                raise URLError("网络中断")
            data = {"abc": {"outputs": {"9": {"images": [{"type": "output", "filename": "a b.png"}]}}}}
        else:
            assert path.startswith("/view?filename=a+b.png")
            return io.BytesIO(PNG)
        return io.BytesIO(json.dumps(data).encode())
    monkeypatch.setattr(comfy, "urlopen", respond)
    await p.ui_test_image("自拍" if reference else "物件近景", "窗边")
    await asyncio.gather(*list(p.jobs))
    result = await p.ui_image_test()
    assert result["status"] == "已生成", result
    assert paths.count("/prompt") == 1 and paths.count("/history/abc") == 2
    assert paths.count("/upload/image") == int(reference)
    await p.ui_character_image_action("workflow_" + kind, "")
    assert not (await p.ui_character_image())["workflows"][kind]


def test_workflow_validation():
    for invalid in ("{}", "[]", '{"nodes":[]}', '{"1":{"class_type":"SaveImage","inputs":{}}}'):
        with pytest.raises(ValueError):
            comfy.parse_workflow(invalid, False)


@pytest.mark.parametrize("entry", [{"status": {"completed": False}}, {"outputs": None}, {}])
async def test_interrupted_history(plugin, monkeypatch, entry):
    job = comfy.ComfyJob(plugin.config.diary, {}, "窗边", 1024)
    job.task = "test"
    monkeypatch.setattr(job, "request", lambda *_: {"test": entry})
    with pytest.raises(ValueError, match="没有返回图片"):
        await job.run(None, 1)
