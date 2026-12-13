"""魔搭 API-Inference 异步生图，一次生成只提交一个任务。"""
import asyncio
import base64
import json
from http.client import IncompleteRead
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


PROTOCOL = "ModelScope 魔搭（异步任务）"


class ModelScopeJob:
    poll_interval = 5

    def __init__(self, config, prompt, limit, progress):
        self.base = config.image_base_url.strip().rstrip("/")
        self.token = config.image_api_key.strip()
        self.payload = {"model": config.image_model.strip(), "prompt": prompt}
        if config.requested_image_size:
            self.payload["size"] = config.requested_image_size
        self.limit = limit
        self.progress = progress
        self.task = ""
        self.usage = {}

    def request(self, request, timeout, download=False):
        if not download:
            request.add_unredirected_header("Authorization", "Bearer " + self.token)
        try:
            with urlopen(request, timeout=timeout) as response:
                if download:
                    return response.read(self.limit + 1)
                result = json.load(response)
        except HTTPError as error:
            if error.code in (408, 429, 500, 502, 503, 504):
                raise
            stage = "下载图片" if download else "查询任务" if self.task else "提交任务"
            raise ValueError(f"魔搭{stage}返回 HTTP {error.code}，请检查令牌、模型和请求参数") from error
        except IncompleteRead as error:
            raise ConnectionError("魔搭响应中断") from error
        if not isinstance(result, dict):
            raise ValueError("魔搭返回的任务信息格式有误")
        return result

    def submit(self, reference, timeout):
        if reference:
            self.payload["image_url"] = "data:image/png;base64," + base64.b64encode(reference).decode()
        request = Request(self.base + "/images/generations", data=json.dumps(self.payload).encode(),
                          headers={"Content-Type": "application/json", "X-ModelScope-Async-Mode": "true"})
        try:
            result = self.request(request, timeout)
        except HTTPError as error:
            # 已拒绝的提交可交给外层重试；网关中断时任务可能已经创建。
            try:
                with error:
                    detail = error.read(4096).decode("utf-8", "replace").lower()
            except (OSError, IncompleteRead) as interrupted:
                raise ValueError("魔搭提交响应中断，未确认任务提交，请先查看任务记录") from interrupted
            if any(word in detail for word in ("insufficient_quota", "insufficient_balance", "quota_exceeded",
                                                "余额不足", "额度不足", "配额已用尽")):
                raise ValueError(f"魔搭提交任务返回 HTTP {error.code}，请检查余额和可用额度") from error
            rejected = error.code == 503 and any(
                word in detail for word in ("queue_full", "queue is full", "队列已满", "未受理"))
            if "task_id" not in detail and (error.code == 429 or rejected):
                raise ConnectionError(f"魔搭提交任务受限（HTTP {error.code}）") from error
            raise ValueError(f"魔搭提交返回 HTTP {error.code}，未确认任务提交，请先查看任务记录") from error
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"魔搭未确认任务提交，请先查看任务记录：{error}") from error
        task = result.get("task_id")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("魔搭未返回任务编号，请检查模型和接口地址")
        self.task = task.strip()
        self.usage = result.get("usage") or {}

    async def run(self, reference, timeout):
        end = monotonic() + timeout
        if not self.task:
            self.progress("正在提交魔搭任务")
            await asyncio.to_thread(self.submit, reference, timeout)
        query = Request(self.base + "/tasks/" + quote(self.task, safe=""),
                        headers={"X-ModelScope-Task-Type": "image_generation"})
        while (remaining := end - monotonic()) > 0:
            result = await asyncio.to_thread(self.request, query, remaining)
            status = result.get("task_status")
            if status == "SUCCEED":
                urls = result.get("output_images")
                url = urls[0] if isinstance(urls, list) and urls else None
                if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                    raise ValueError("魔搭任务已完成，未返回可用的图片地址")
                self.progress("正在下载魔搭图片")
                data = await asyncio.to_thread(self.request, Request(url), min(timeout, 60), True)
                return data, result.get("usage") or self.usage
            if status in ("FAILED", "CANCELED", "CANCELLED", "EXPIRED"):
                raise ValueError(f"魔搭生图任务失败（{status}）：{str(result.get('message') or '请检查模型和输入参数')[:200]}")
            if status not in ("PENDING", "QUEUED", "RUNNING", "WAITING", "PROCESSING"):
                raise ValueError(f"魔搭返回未知任务状态：{status or '空'}")
            self.progress("魔搭正在生成" if status == "RUNNING" else "魔搭任务排队中")
            await asyncio.sleep(min(self.poll_interval, max(0, end - monotonic())))
        raise TimeoutError("等待魔搭任务超时")
