"""ComfyUI API 工作流、参考图上传与队列结果读取。"""
import asyncio
import hashlib
import json
import secrets
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

PROTOCOL = "ComfyUI 原生工作流"


def parse_workflow(content, reference):
    if len(content.encode()) > 512 * 1024:
        raise ValueError("工作流请控制在 512 KiB 以内")
    try:
        graph = json.loads(content)
    except ValueError as error:
        raise ValueError("请选择有效的 JSON 文件") from error
    if not isinstance(graph, dict) or not graph or not all(
            isinstance(node, dict) and node.get("class_type") and isinstance(node.get("inputs"), dict)
            for node in graph.values()):
        raise ValueError("请从 ComfyUI 导出 API 格式工作流")
    inputs = json.dumps([n["inputs"] for n in graph.values()])
    if "{{prompt}}" not in inputs:
        raise ValueError("请在正向提示词里填写 {{prompt}}")
    if reference != ("{{reference_image}}" in inputs):
        raise ValueError("参考图工作流需要 {{reference_image}}，文生图工作流请移除此项")
    return graph


def fill(value, fields):
    if isinstance(value, dict):
        return {k: fill(v, fields) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, fields) for v in value]
    if isinstance(value, str):
        if value in fields:
            return fields[value]
        return value.replace("{{negative_prompt}}", fields["{{negative_prompt}}"]).replace("{{prompt}}", fields["{{prompt}}"])
    return value


class ComfyJob:
    def __init__(self, config, graph, prompt, limit):
        self.base = config.image_base_url.rstrip("/")
        key = config.image_api_key.strip()
        self.headers = {"Authorization": "Bearer " + key} if key else {}
        self.limit = limit
        self.graph = graph
        self.fields = {"{{prompt}}": prompt, "{{negative_prompt}}": config.image_negative_prompt,
                       "{{seed}}": secrets.randbits(50)}
        size = config.requested_image_size
        if size:
            self.fields["{{width}}"], self.fields["{{height}}"] = map(int, size.split("x"))
        elif any(t in json.dumps(graph) for t in ("{{width}}", "{{height}}")):
            raise ValueError("工作流使用了宽高占位符，请在模型设置选择具体尺寸")
        self.task = ""

    def request(self, path, timeout, data=None, mime="application/json"):
        headers = dict(self.headers)
        if data:
            headers["Content-Type"] = mime
        req = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(req, timeout=timeout) as response:
                if path.startswith("/view?"):
                    return response.read(self.limit + 1)
                return json.load(response)
        except HTTPError as error:
            if error.code not in (408, 429) and error.code < 500:
                raise ValueError(f"ComfyUI {path.split('?')[0]} 返回 HTTP {error.code}，请检查地址、权限和工作流节点") from error
            raise

    def submit(self, reference, timeout):
        if reference:
            boundary = secrets.token_hex(16)
            name = "maiweave-" + hashlib.sha256(reference).hexdigest()[:20] + ".png"
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
                    'Content-Type: image/png\r\n\r\n').encode() + reference + f"\r\n--{boundary}--\r\n".encode()
            upload = self.request("/upload/image", timeout, body, "multipart/form-data; boundary=" + boundary)
            self.fields["{{reference_image}}"] = "/".join(filter(None, (upload.get("subfolder"), upload["name"])))
        body = json.dumps({"prompt": fill(self.graph, self.fields)}).encode()
        try:
            result = self.request("/prompt", timeout, body)
        except (URLError, OSError, ValueError) as error:
            raise ValueError(f"ComfyUI 未确认入队，请检查工作流和队列：{error}") from error
        self.task = result.get("prompt_id")
        if not self.task:
            raise ValueError("ComfyUI 未返回任务编号，请检查 API 工作流")

    async def run(self, reference, timeout):
        if not self.task:
            await asyncio.to_thread(self.submit, reference, timeout)
        end = monotonic() + timeout
        while monotonic() < end:
            history = await asyncio.to_thread(self.request, "/history/" + quote(self.task, safe=""),
                                              min(30, max(1, end - monotonic())))
            entry = history.get(self.task)
            if entry is not None:
                if (entry.get("status") or {}).get("status_str") == "error":
                    raise ValueError("ComfyUI 工作流执行失败，请在队列中查看节点错误")
                outputs = entry.get("outputs")
                if not isinstance(outputs, dict) or not outputs:
                    raise ValueError("ComfyUI 任务没有返回图片，请查看队列中的执行结果")
                images = [img for node in outputs.values() for img in (node.get("images") or [])
                          if img.get("type") == "output"]
                if not images:
                    raise ValueError("请在 ComfyUI 工作流末尾连接保存图像节点")
                query = urlencode({k: images[0].get(k, "") for k in ("filename", "subfolder", "type")})
                return await asyncio.to_thread(self.request, "/view?" + query, max(1, end - monotonic())), {}
            await asyncio.sleep(1)
        raise TimeoutError("ComfyUI 排队或生成超时")
