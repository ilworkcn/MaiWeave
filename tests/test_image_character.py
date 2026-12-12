"""角色卡入镜、展示要求、图片复用与模型调用。"""
import asyncio
import json
import pytest
from test_plugin import plugin
from test_diary_images import service, PNG
from test_qzone import prepare
from test_life_images import setup


@pytest.mark.parametrize("enabled,visible", [(True, True), (True, False), (False, True)])
async def test_character_only_in_person_shots(plugin, monkeypatch, enabled, visible):
    p = plugin
    now, day = prepare(p)
    service(p, monkeypatch)
    p.config.diary.image_character_enabled = enabled
    p.config.diary.image_character_appearance = "黑色齐肩发，棕色眼睛"
    p.config.diary.image_character_clothing = "米白色针织衫"
    prompts = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt: (prompts.append(prompt) or PNG, {}))
    p.diary_publisher.images.put("diary_publication", {"id": day, "status": "草稿", "content": "麦麦在窗边折书签"})
    p.ctx.llm.generate.side_effect = None
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "折书签", "image_prompt": "窗边折书签", "character_visible": visible})}
    await p.diary_publisher.illustrate(day, now)
    assert ("黑色齐肩发" in prompts[-1]) == (enabled and visible)
    assert ("米白色针织衫" in prompts[-1]) == (enabled and visible)
    assert p.ctx.llm.generate.await_count == 1
    assert "黑色齐肩发" not in p.ctx.llm.generate.call_args.args[0]


async def test_shared_card_auto_space_uses_one_model_call(plugin, monkeypatch):
    p = plugin
    now, day = prepare(p)
    service(p, monkeypatch)
    p.config.diary.image_character_enabled = True
    p.config.diary.image_enabled = True
    p.config.diary.image_character_appearance = "黑色齐肩发"
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "窗边折纸", "image_prompt": "麦麦在窗边折纸", "character_visible": True})}
    row = await p.diary_publisher.prepare(day, now)
    assert row["image_character_visible"] is True
    assert p.ctx.llm.generate.await_count == 1


async def test_framing_card_changes_reuse_and_owner(plugin, monkeypatch):
    p = plugin
    now, event = setup(p, monkeypatch)
    p.config.diary.image_character_enabled = True
    p.config.diary.image_character_appearance = "黑色齐肩发"
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "折纸", "image_prompt": "麦麦折书签", "character_visible": True})}
    prompts = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt: (prompts.append(prompt) or PNG, {}))
    job = await p.show_life("send", event["id"], framing="想看看你折纸的样子", stream_id="chat-a")
    await asyncio.gather(*list(p.jobs))
    assert p.store.get("job", job["task_id"])["status"] == "已完成"
    row = p.store.get("experience_image", event["id"])
    assert row["image_character_visible"] is True
    assert "想看看你折纸的样子" in p.ctx.llm.generate.call_args.args[0]
    assert "本次用户的拍摄要求：想看看你折纸的样子" in prompts[-1]
    assert len(p.ctx.llm.generate.call_args.args[0]) < 6000
    count = p.ctx.llm.generate.await_count
    p.config.diary.image_character_appearance = "新发型"
    await p.show_life("send", event["id"], framing="另一构图", stream_id="chat-a")
    assert p.store.get("experience_image", event["id"])["image_file"] == row["image_file"]
    assert p.ctx.llm.generate.await_count == count
    with pytest.raises(ValueError, match="不属于"):
        await p.show_life("send", event["id"], stream_id="other")
    assert "黑色齐肩发" not in str(p.life_images.context("chat-a"))


async def test_manual_prompt_and_fixed_test(plugin, monkeypatch):
    p = plugin
    now, day = prepare(p)
    service(p, monkeypatch)
    p.config.diary.image_character_enabled = True
    p.config.diary.image_character_appearance = "黑色齐肩发"
    p.diary_publisher.images.put("diary_publication", {"id": day, "status": "草稿", "content": "麦麦折纸"})
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "折纸", "image_prompt": "模型改写描述", "character_visible": True})}
    row = await p.diary_publisher.illustrate(day, now, "手写的人物构图")
    assert row["image_prompt"] == "手写的人物构图"
    p.ctx.llm.generate.reset_mock()
    p.config.diary.image_character_reference_enabled = True
    p.config.diary.image_character_reference_url = "https://example.com/character.png"
    prompts = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt: (prompts.append(prompt) or PNG, {}))
    await p.ui_test_image()
    await asyncio.gather(*list(p.jobs))
    p.ctx.llm.generate.assert_not_awaited()
    assert "黑色齐肩发" not in prompts[-1]
    assert "拍摄构图：" not in prompts[-1]
    assert p.config.diary.image_style in prompts[-1]


async def test_enable_card_after_old_image_cleaned(plugin, monkeypatch):
    from maiweave.core.image_retention import ImageRetention
    from datetime import timedelta
    p = plugin
    now, event = setup(p, monkeypatch)
    await p.life_images.send(event["id"], "chat-a", now)
    row = p.store.get("experience_image", event["id"])
    assert "image_character_visible" not in row
    ImageRetention(p.store, p.config, p.ctx.paths.data_dir).clean(now + timedelta(days=100))
    p.config.diary.image_character_enabled = True
    p.config.diary.image_character_appearance = "黑色齐肩发"
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "折纸", "image_prompt": "麦麦折纸", "character_visible": True})}
    before = p.ctx.llm.generate.await_count
    await p.life_images.send(event["id"], "chat-a", now)
    assert p.ctx.llm.generate.await_count == before + 1
    assert p.store.get("experience_image", event["id"])["image_character_visible"] is True


async def test_generate_card_uses_native_personality_and_selected_model(plugin):
    p = plugin
    p.config.models.image_prompt = "replyer"
    p.ctx.config.get.return_value = {"personality": "黑发，喜欢散步", "multiple_reply_style": ["旧角色"]}
    p.ctx.llm.generate.side_effect = None
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"appearance":"黑色齐肩发", "clothing":"米白色针织衫"})}
    await p.ui_generate_character()
    await asyncio.gather(*list(p.jobs))
    p.ctx.config.get.assert_awaited_with("personality")
    assert "喜欢散步" in p.ctx.llm.generate.call_args.args[0]
    assert "旧角色" not in p.ctx.llm.generate.call_args.args[0]
    assert p.ctx.llm.generate.call_args.kwargs["task_name"] == "replyer"
    state = await p.ui_character_image()
    assert state["draft"]["appearance"] == "黑色齐肩发"
    assert not state["generating"]
    assert p.config.diary.image_character_appearance == ""
    assert p.store.all("model_usage")[-1]["feature"] == "配图提示词"


@pytest.mark.parametrize("visible", [True, False])
async def test_reference_only_for_character(plugin, monkeypatch, visible):
    p = plugin
    now, day = prepare(p)
    service(p, monkeypatch)
    cfg = p.config.diary
    cfg.image_character_enabled = True
    cfg.image_character_reference_enabled = True
    cfg.image_character_reference_url = "https://example.com/character.png"
    captured = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt, reference="": (captured.append((prompt, reference)) or PNG, {}))
    p.diary_publisher.images.put("diary_publication", {"id":day, "status":"草稿", "content":"窗边折纸"})
    p.ctx.llm.generate.side_effect = None
    p.ctx.llm.generate.return_value = {"success":True, "response":json.dumps({"content":"折纸", "image_prompt":"窗边折纸", "character_visible":visible})}
    await p.diary_publisher.illustrate(day, now)
    assert captured[-1][1] == (cfg.image_character_reference_url if visible else "")
    assert p.store.all("model_usage")[-1]["task"] == ("images/edits" if visible else "images/generations")


async def test_reference_request_multipart_and_unsupported(plugin, monkeypatch):
    import io
    from urllib.error import HTTPError
    import maiweave.integrations.diary_images as module
    p = plugin
    requests = []
    def open_url(request, timeout):
        if isinstance(request, str):
            return io.BytesIO(PNG)
        requests.append(request)
        return io.BytesIO(json.dumps({"data":[{"b64_json": __import__("base64").b64encode(PNG).decode()}]}).encode())
    monkeypatch.setattr(module, "urlopen", open_url)
    images = p.diary_publisher.images
    data, _ = images.request("人物在折纸", "https://example.com/character.png")
    assert data == PNG
    req = requests[0]
    assert req.full_url.endswith("/images/edits")
    assert b'name="image"; filename="character.png"' in req.data
    assert PNG[:8] in req.data
    assert "人物在折纸".encode() in req.data
    def unsupported(request, timeout):
        if isinstance(request, str): return io.BytesIO(PNG)
        raise HTTPError(request.full_url, 404, "Not found", {}, io.BytesIO(b'{"error":{"code":"model_not_found","message":"the requested model is unavailable"}}'))
    monkeypatch.setattr(module, "urlopen", unsupported)
    with pytest.raises(RuntimeError, match="images/edits.*404.*model_not_found"):
        images.request("人物", "https://example.com/character.png")


async def test_uploaded_reference_priority_replace_remove_and_aliyun(plugin, monkeypatch):
    import base64, io
    import maiweave.integrations.diary_images as module
    p = plugin
    images = p.diary_publisher.images
    p.config.diary.image_character_reference_url = "https://example.com/old.png"
    await p.ui_character_image_action("upload", base64.b64encode(PNG).decode())
    assert images.reference_source() == images.reference_path
    view = await p.ui_character_image()
    assert view["uploaded"] and view["preview"].startswith("data:image/jpeg;base64,")
    await p.ui_character_image_action("upload", base64.b64encode(PNG).decode())
    assert len(list(images.reference_path.parent.glob("character_reference*"))) == 1
    requests=[]
    def request(req, timeout):
        requests.append(req)
        return io.BytesIO(json.dumps({"data":[{"b64_json":base64.b64encode(PNG).decode()}]}).encode())
    monkeypatch.setattr(module,"urlopen",request)
    p.config.diary.image_reference_protocol = "通义千问兼容接口"
    images.request("人物画面", images.reference_source())
    req=requests[-1]
    payload=json.loads(req.data)
    assert req.full_url.endswith("/images/generations")
    assert payload["image"].startswith("data:image/png;base64,")
    assert payload["size"] == "1024x768"
    await p.ui_character_image_action("remove")
    assert not images.reference_path.exists()
    assert images.reference_source() == p.config.diary.image_character_reference_url


async def test_reference_chunk_upload_and_abort(plugin):
    import base64
    p = plugin
    data = base64.b64encode(PNG).decode()
    await p.ui_character_image_action("begin")
    for start in range(0, len(data), 32):
        await p.ui_character_image_action("append", data[start:start+32])
    await p.ui_character_image_action("finish")
    path=p.diary_publisher.images.reference_path
    original=path.read_bytes()
    assert not path.with_suffix(".upload").exists()
    await p.ui_character_image_action("begin")
    await p.ui_character_image_action("append", data)
    await p.ui_character_image_action("abort")
    assert path.read_bytes() == original
    assert not path.with_suffix(".upload").exists()


async def test_character_settings_saved_reloaded_and_validated(plugin):
    from pydantic import ValidationError
    from maiweave.integrations.diary_images import DiaryImages
    p = plugin
    images = p.diary_publisher.images
    await p.ui_save_character(json.dumps({"image_character_enabled": True, "image_character_appearance": "银发",
                                        "chat_image_style": "水彩", "image_character_reference_enabled": True}))
    assert p.config.diary.image_character_appearance == "银发"
    assert p.config.diary.image_character_reference_enabled
    p.config.diary.image_character_appearance = "配置中的旧值"
    DiaryImages(p.engine, p.ctx, p.config)
    assert p.config.diary.image_character_appearance == "银发"
    with pytest.raises(ValidationError):
        await p.ui_save_character(json.dumps({"image_character_appearance": "长" * 801}))
    assert images.character_settings()["image_character_appearance"] == "银发"
    with pytest.raises(ValueError):
        await p.ui_save_character(json.dumps({"image_api_key": "other"}))


async def test_character_migrates_existing_values_once(plugin):
    from maiweave.integrations.diary_images import DiaryImages
    p = plugin
    with p.store.db:
        p.store.delete("image_settings", "character")
    p.config.diary.image_style = "原有风格"
    p.config.diary.image_character_appearance = "原有外貌"
    images = DiaryImages(p.engine, p.ctx, p.config)
    assert images.character_settings()["image_style"] == "原有风格"
    assert p.store.get("image_settings", "character")["image_character_appearance"] == "原有外貌"


async def test_lifestyle_preset_and_framing(plugin):
    from maiweave.config import LIFE_IMAGE_STYLE
    state = await plugin.ui_character_image()
    assert state["style_preset"]["chat_image_style"] == LIFE_IMAGE_STYLE
    assert state["style_preset"]["image_style"] == LIFE_IMAGE_STYLE
    assert len(LIFE_IMAGE_STYLE) <= 800
    assert "夜间" in LIFE_IMAGE_STYLE and "自拍" not in LIFE_IMAGE_STYLE
    assert "前置自拍" in plugin.diary_publisher.images.instruction()
    assert "旁观抓拍" in plugin.diary_publisher.images.instruction()
    await plugin.ui_save_character(json.dumps(state["style_preset"]))
    assert plugin.config.diary.chat_image_style == LIFE_IMAGE_STYLE


async def test_image_use_follows_plugin_config(plugin):
    from maiweave.integrations.diary_images import DiaryImages
    p = plugin
    saved = p.store.get("image_settings", "character")
    saved.update(chat_images_enabled=True, image_enabled=True)
    with p.store.db:
        p.store.put("image_settings", saved)
    p.config.diary.chat_images_enabled = False
    p.config.diary.image_enabled = False
    DiaryImages(p.engine, p.ctx, p.config)
    assert not p.config.diary.chat_images_enabled
    assert not p.config.diary.image_enabled
    fields = p.get_webui_config_schema()["sections"]["image_use"]["fields"]
    assert set(fields) == {"chat_images_enabled", "image_enabled"}
    with pytest.raises(ValueError):
        await p.ui_save_character(json.dumps({"image_enabled": True}))


@pytest.mark.parametrize("selfie", [True, False])
async def test_selfie_composition_only_for_selfie(plugin, monkeypatch, selfie):
    from maiweave.integrations.diary_images import SELFIE_COMPOSITION
    p = plugin
    now, event = setup(p, monkeypatch)
    prompts = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt: (prompts.append(prompt) or PNG, {}))
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "手作", "image_prompt": "桌旁展示兔子", "selfie": selfie})}
    await p.life_images.send(event["id"], "chat-a", now, framing="展示手作")
    assert (SELFIE_COMPOSITION in prompts[-1]) == selfie
    assert p.store.get("experience_image", event["id"])["image_selfie"] == selfie
    assert p.ctx.llm.generate.await_count == 1


async def test_manual_scene_drops_previous_selfie(plugin, monkeypatch):
    from maiweave.integrations.diary_images import SELFIE_COMPOSITION
    p = plugin
    now, day = prepare(p)
    service(p, monkeypatch)
    p.config.diary.image_character_enabled = False
    p.diary_publisher.images.put("diary_publication", {"id": day, "status": "草稿", "content": "手作", "image_selfie": True})
    prompts = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt: (prompts.append(prompt) or PNG, {}))
    await p.diary_publisher.illustrate(day, now, "桌面上兔子的特写")
    assert SELFIE_COMPOSITION not in prompts[-1]


@pytest.mark.parametrize("entry", ["追问", "自然交流", "主动表达", "空间"])
@pytest.mark.parametrize("selfie", [True, False])
async def test_selfie_uses_reference_across_entries(plugin, monkeypatch, entry, selfie):
    p = plugin
    now, event = setup(p, monkeypatch)
    cfg = p.config.diary
    cfg.image_character_enabled = True
    cfg.image_character_reference_enabled = True
    cfg.image_character_reference_url = "https://example.com/character.png"
    cfg.image_character_appearance = "黑色齐肩发"
    captured = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt, reference="": (captured.append((prompt, reference)) or PNG, {}))
    answer = {"success": True, "response": json.dumps({"content": "展示手作", "image_prompt": "麦麦拿着兔子自拍" if selfie else "桌面兔子近景", "selfie": selfie, "character_visible": False})}
    if entry == "空间":
        now, day = prepare(p)
        cfg.image_enabled = True
        p.ctx.llm.generate.return_value = answer
        row = await p.diary_publisher.prepare(day, now)
    else:
        p.ctx.llm.generate.return_value = answer
        if entry == "追问":
            await p.life_images.requested(event["id"], "chat-a", now, framing="发张自拍" if selfie else "看看桌面兔子")
        else:
            receipt = {"id": "selfie-share", "session": "chat-a", "created": now.isoformat(), "mode": entry,
                       "outcome": "实际已发送", "sent_at": now.isoformat(), "experience_id": event["id"], "image_requested": True}
            with p.store.db:
                p.store.put("share_receipt", receipt)
            await p.living.share_images(now)
            await p.living.share_images(now)
            assert p.store.get("share_receipt", receipt["id"])["image_delivery"] == "已发送"
            assert len(p.living.receipts.sent_times("chat-a", now.tzinfo)) == 1
        row = p.store.get("experience_image", event["id"])
        assert p.ctx.send.image.await_count == 1
        assert p.life_images.context("chat-a")[-1]["experience_id"] == event["id"]
    assert row["image_character_visible"] is selfie
    assert len(captured) == 1 and captured[0][1] == (cfg.image_character_reference_url if selfie else "")
    assert ("黑色齐肩发" in captured[0][0]) == selfie
    assert ("拍摄构图：" in captured[0][0]) == selfie
    style = cfg.image_style if entry == "空间" else cfg.chat_image_style
    assert style in captured[0][0]
    assert p.ctx.llm.generate.await_count == 1


async def test_failed_selfie_retry_changes_to_object(plugin, monkeypatch):
    p = plugin
    now, event = setup(p, monkeypatch)
    p.config.diary.image_character_enabled = True
    p.config.diary.image_character_reference_enabled = True
    p.config.diary.image_character_reference_url = "https://example.com/character.png"
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "手作", "image_prompt": "展示兔子自拍", "selfie": True})}
    def fail(prompt, reference=""):
        raise TimeoutError("生图超时")
    monkeypatch.setattr(p.life_images.images, "request", fail)
    with pytest.raises(TimeoutError):
        await p.life_images.send(event["id"], "chat-a", now, framing="自拍")
    p.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"content": "手作", "image_prompt": "桌面兔子特写", "selfie": False, "character_visible": False})}
    captured = []
    monkeypatch.setattr(p.life_images.images, "request", lambda prompt, reference="": (captured.append((prompt, reference)) or PNG, {}))
    await p.life_images.send(event["id"], "chat-a", now, framing="只看桌面的兔子")
    assert captured[0][1] == "" and "拍摄构图：" not in captured[0][0]
    assert "只看桌面的兔子" in captured[0][0]
    assert p.ctx.send.image.await_count == 1
    assert len(p.store.all("image_delivery")) == 1


async def test_character_trial_switches_scene_and_config_test(plugin, monkeypatch):
    """试画按场景留存，配置测试继续使用固定场景。"""
    from datetime import timedelta
    from pathlib import Path
    p = plugin
    service(p, monkeypatch)
    cfg = p.config.diary
    cfg.image_character_enabled = cfg.image_character_reference_enabled = True
    cfg.image_character_reference_url = "https://example.com/character.png"
    cfg.image_character_appearance = "黑色齐肩发"
    cfg.chat_image_style = "聊天画风"
    cfg.image_style = "空间画风"
    captured = []
    monkeypatch.setattr(type(p.diary_publisher.images), "request", lambda self, prompt, reference="": (captured.append((prompt, reference)) or PNG, {}))
    for scene in ("自拍", "物件近景", ""):
        job = await p.ui_test_image(scene, "展示刚做好的小兔")
        await asyncio.gather(*list(p.jobs))
        assert p.store.get("job", job["task_id"])["status"] == "已完成"
        result = await p.ui_character_trial()
        assert result["image"] and result["status"] == "已生成"
        assert result["scene"] == (scene or "配置测试")
        prompt, reference = captured[-1]
        assert ("拍摄构图：" in prompt) == (scene == "自拍")
        assert reference == (cfg.image_character_reference_url if scene == "自拍" else "")
        assert ("聊天画风" if scene else "空间画风") in prompt
        assert len(list((Path(p.ctx.paths.data_dir) / "diary_images").iterdir())) == len(captured)
        assert result["trial_prompt"] == prompt and result["trial_reference"] == bool(reference)
        assert len(result["history"]) == len(captured) - 1
        assert all(h["image"] and h["scene"] != "配置测试" for h in result["history"])
    for i in range(4):
        await p.ui_test_image("物件近景", f"苹果{i}")
        await asyncio.gather(*list(p.jobs))
    assert len((await p.ui_character_trial())["history"]) == 3
    p.retention.images.clean(p.now())
    assert len(list((Path(p.ctx.paths.data_dir) / "diary_images").iterdir())) == 4
    p.retention.images.clean(p.now() + timedelta(days=91))
    cleaned = await p.ui_character_trial()
    assert not cleaned["history"] and not cleaned["trial_prompt"] and cleaned["seconds"] is None
    assert p.store.all("image_test") == [{"id": "latest", "image_status": "配图已按保留设置清理"}]
    p.ctx.llm.generate.assert_not_awaited()
    p.ctx.send.image.assert_not_awaited()
    assert p.store.all("experience_image") == []


async def test_failed_trial_hides_previous_preview(plugin, monkeypatch):
    p = plugin
    service(p, monkeypatch)
    await p.ui_test_image("物件近景", "热茶")
    await asyncio.gather(*list(p.jobs))
    def fail(self, prompt):
        raise TimeoutError("图片服务超时")
    monkeypatch.setattr(type(p.diary_publisher.images), "request", fail)
    await p.ui_test_image("物件近景", "蛋包饭")
    await asyncio.gather(*list(p.jobs))
    result = await p.ui_character_trial()
    assert result["status"] == "生成失败" and result["image"] == ""
    assert "超时" in result["error"]

async def test_clean_old_trial_metadata_and_protect_current_test(plugin):
    from datetime import timedelta
    now = plugin.now()
    with plugin.store.db:
        for key in ("old", "latest"):
            plugin.store.put("image_test", {"id": key, "image_status": "配图已按保留设置清理",
                                           "trial_prompt": "旧提示词", "trial_reference": True})
    plugin.retention.images.clean(now)
    assert not plugin.store.find("image_test", "old")
    assert not plugin.store.get("image_test", "latest").get("trial_prompt")
    for status in ("等待生成", "生成中", "生成失败"):
        row = {"id": "latest", "image_status": status, "tested_at": now.isoformat(), "trial_prompt": "试画"}
        with plugin.store.db:
            plugin.store.put("image_test", row)
        plugin.retention.images.clean(now)
        assert plugin.store.get("image_test", "latest") == row
        plugin.retention.images.clean(now + timedelta(days=91))
        assert bool(plugin.store.get("image_test", "latest").get("trial_prompt")) == (status != "生成失败")
