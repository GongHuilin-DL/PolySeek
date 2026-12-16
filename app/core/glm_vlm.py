# app/core/glm_vlm.py
"""智谱 GLM 视觉标注适配器（云端）。

实现与 Qwen25VlClient / MockVlmClient 完全相同的 caption(image_bytes) -> VlmResult 端口，
因此标注服务 / GPU 调度器可无差别替换，检索编排层零改动。

环境变量:
  ZHIPU_API_KEY   必填
  GLM_VLM_MODEL   默认 glm-4.6v-flash
"""
from __future__ import annotations

import base64
import io
import json
import os
import random
import re
import threading
import time

import httpx
from PIL import Image

from app.core.vlm import VlmResult, _extract_json, _salvage

ENDPOINT = "https://open.bigmodel.cn/api/paas/v4/chat/completions"

FATAL_CODES = {"1001", "1002", "1003", "1113"}      # 鉴权失败 / 余额不足
BLOCKED_CODES = {"1301"}                            # 内容安全拦截
RETRY_CODES = {"1302", "1303", "1305"}              # 并发/频率/服务过载


class GlmFatal(RuntimeError):
    """鉴权/余额类错误：立即终止全量，不做无意义重试。"""


class GlmBlocked(RuntimeError):
    """内容安全拦截：跳过该资产，不重试。"""


class GlmVlmClient:
    PROMPT = (
        "请描述这张图片的内容，并给出 6-12 个中文标签，判断是否含马赛克。"
        "以 JSON 返回：{\"description\": \"...\", \"tags\": [...], \"has_mosaic\": false}\n"
        "只输出 JSON 本身，不要输出代码块标记或任何额外说明。"
        "标签用可检索的场景/构图/视觉属性词，不要用人名。"
    )

    def __init__(self, model: str | None = None, api_key: str | None = None,
                 max_side: int = 1024, jpeg_quality: int = 85,
                 max_tokens: int = 512, temperature: float = 0.01,
                 timeout: float = 120.0, max_retries: int = 5,
                 http: httpx.Client | None = None):
        self.model = model or os.getenv("GLM_VLM_MODEL") or "glm-4.6v-flash"
        self.api_key = api_key or os.getenv("ZHIPU_API_KEY") or ""
        if not self.api_key:
            raise GlmFatal("缺少 ZHIPU_API_KEY 环境变量")
        self.max_side = max_side
        self.jpeg_quality = jpeg_quality
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.max_retries = max_retries
        self._http = http or httpx.Client(timeout=timeout)
        self._url_mode = "raw"          # raw base64（智谱惯例）；失败时自愈切 dataurl
        self._mode_lock = threading.Lock()
        self._local = threading.local()  # 线程安全地暴露 last_raw / last_usage

    # ---- 便于批量脚本记录，不属于端口契约 ----
    @property
    def last_raw(self) -> str:
        return getattr(self._local, "raw", "")

    @property
    def last_usage(self) -> dict:
        return getattr(self._local, "usage", {})

    def _encode(self, image_bytes: bytes) -> str:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail((self.max_side, self.max_side))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.jpeg_quality)
        return base64.b64encode(buf.getvalue()).decode()

    @staticmethod
    def _strip_fence(text: str) -> str:
        m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
        return m.group(1).strip() if m else text.strip()

    def _post(self, payload: dict) -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json"}
        delay = 1.0
        last_err = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                r = self._http.post(ENDPOINT, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_err = f"{type(e).__name__}: {e}"
                time.sleep(delay + random.random())
                delay = min(delay * 2, 30)
                continue

            if r.status_code == 200:
                return r.json()

            body = r.text
            code = ""
            try:
                err = r.json().get("error") or {}
                code = str(err.get("code", ""))
                last_err = f"HTTP {r.status_code} code={code} {err.get('message', '')[:200]}"
            except Exception:
                last_err = f"HTTP {r.status_code} {body[:200]}"

            if r.status_code in (401, 403) or code in FATAL_CODES:
                raise GlmFatal(last_err)
            if code in BLOCKED_CODES or "敏感" in body or "不安全" in body:
                raise GlmBlocked(last_err)
            if r.status_code == 429 or r.status_code >= 500 or code in RETRY_CODES:
                ra = r.headers.get("Retry-After")
                time.sleep(float(ra) if ra and ra.isdigit() else delay + random.random())
                delay = min(delay * 2, 30)
                continue
            # 其余 4xx：可能是图片编码形式不对，自愈切换一次
            if r.status_code == 400 and self._url_mode == "raw" and (
                    "image" in body.lower() or "url" in body.lower()):
                with self._mode_lock:
                    self._url_mode = "dataurl"
                raise _SwitchMode(last_err)
            raise RuntimeError(last_err)
        raise RuntimeError(f"重试 {self.max_retries} 次仍失败: {last_err}")

    def caption(self, image_bytes: bytes) -> VlmResult:
        b64 = self._encode(image_bytes)
        for attempt in range(2):
            mode = self._url_mode
            url = b64 if mode == "raw" else f"data:image/jpeg;base64,{b64}"
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": url}},
                    {"type": "text", "text": self.PROMPT},
                ]}],
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "stream": False,
            }
            try:
                data = self._post(payload)
                break
            except _SwitchMode:
                if attempt == 1:
                    raise
                continue

        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if isinstance(content, list):   # 兼容多模态分片返回
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        self._local.raw = content
        self._local.usage = data.get("usage") or {}

        text = self._strip_fence(content)
        d = _extract_json(text) or _salvage(text)
        if d is not None:
            tags = [str(t).strip() for t in (d.get("tags") or []) if str(t).strip()]
            hm = d.get("has_mosaic", False)
            if isinstance(hm, str):
                hm = hm.strip().lower() == "true"
            return VlmResult(description=str(d.get("description", "")).strip(),
                             tags=list(dict.fromkeys(tags)), has_mosaic=bool(hm))
        return VlmResult(description=text, tags=[], has_mosaic=False)


class _SwitchMode(Exception):
    pass