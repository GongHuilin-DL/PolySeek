# app/core/vlm.py
"""VLM 标注客户端端口。

MockVlmClient：确定性假结果，测试/验收用，不依赖真实模型和显存。
Qwen25VlClient：真实 Qwen2.5-VL，懒加载，可 unload() 释放显存供 GPU 调度器切换。

两者实现相同的 caption(image_bytes) -> VlmResult 接口。
"""
from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from typing import Protocol

from PIL import Image


@dataclass
class VlmResult:
    description: str = ""
    tags: list = field(default_factory=list)
    has_mosaic: bool = False


class VlmClient(Protocol):
    def caption(self, image_bytes: bytes) -> VlmResult: ...


class MockVlmClient:
    """确定性假 VLM：基于图片哈希生成稳定结果，用于测试和冒烟验收。"""

    def caption(self, image_bytes: bytes) -> VlmResult:
        import hashlib
        h = hashlib.sha256(image_bytes).hexdigest()[:8]
        return VlmResult(
            description=f"自动标注：测试图片 {h}",
            tags=["ai标注", "测试"],   # 2 个标签，匹配测试期望
            has_mosaic=False,
        )


def _extract_json(text: str) -> dict | None:
    """从后往前提取最后一个含 description/tags 的合法 JSON 对象。

    必须从后往前：PROMPT 自带 JSON 示例（其 tags 为 [...] 是非法 JSON），
    从前往后找会命中示例，解析失败后退化成整段文本。
    """
    if not text:
        return None
    for end in range(len(text) - 1, -1, -1):
        if text[end] != "}":
            continue
        depth = 0
        for start in range(end, -1, -1):
            ch = text[start]
            if ch == "}":
                depth += 1
            elif ch == "{":
                depth -= 1
                if depth == 0:
                    try:
                        d = json.loads(text[start:end + 1])
                    except (json.JSONDecodeError, ValueError):
                        break
                    if isinstance(d, dict) and ("description" in d or "tags" in d):
                        return d
                    break
    return None


def _salvage(text: str) -> dict | None:
    """JSON 整体解析失败时的字段级兜底（描述里含花括号等场景）。"""
    m = re.search(r'"description"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if not m:
        return None
    raw = m.group(1)
    try:
        desc = json.loads('"' + raw + '"')
    except (json.JSONDecodeError, ValueError):
        desc = raw
    tags = []
    mt = re.search(r'"tags"\s*:\s*\[(.*?)\]', text, re.S)
    if mt:
        for t in re.findall(r'"((?:[^"\\]|\\.)*)"', mt.group(1)):
            try:
                tags.append(json.loads('"' + t + '"'))
            except (json.JSONDecodeError, ValueError):
                tags.append(t)
    hm = re.search(r'"has_mosaic"\s*:\s*(true|false)', text)
    return {"description": desc, "tags": tags,
            "has_mosaic": (hm.group(1) == "true") if hm else False}


class Qwen25VlClient:
    """真实 Qwen2.5-VL 客户端。

    懒加载：首次调用才加载权重。
    提示词要求返回 JSON {"description": ..., "tags": [...], "has_mosaic": bool}。
    解码：greedy（do_sample=False），保证评测集可复现。
    """

    PROMPT = (
        "请描述这张图片的内容，并给出 6-12 个中文标签，判断是否含马赛克。"
        "以 JSON 返回：{\"description\": \"...\", \"tags\": [...], \"has_mosaic\": false}"
    )

    def __init__(self, model_id: str = "Qwen/Qwen2.5-VL-7B-Instruct", device: str = "auto",
                 max_new_tokens: int = 256,
                 min_pixels: int = 256 * 28 * 28,
                 max_pixels: int = 1024 * 28 * 28):
        self.model_id = model_id
        self.device = device
        self.max_new_tokens = max_new_tokens
        self.min_pixels = min_pixels
        self.max_pixels = max_pixels      # 限制视觉 token 数，抑制大图显存峰值
        self._model = None
        self._processor = None
        self._device = None

    def _load(self):
        if self._model is not None:
            return
        import torch
        from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration

        device = ("cuda" if torch.cuda.is_available() else "cpu") if self.device == "auto" else self.device
        self._device = device
        self._processor = AutoProcessor.from_pretrained(
            self.model_id, min_pixels=self.min_pixels, max_pixels=self.max_pixels)

        dtype = torch.float16 if device == "cuda" else torch.float32
        try:
            model = Qwen2_5_VLForConditionalGeneration.from_pretrained(self.model_id, dtype=dtype)
        except TypeError:
            model = Qwen2_5_VLForConditionalGeneration.from_pretrained(self.model_id, torch_dtype=dtype)
        self._model = model.to(device).eval()

    def caption(self, image_bytes: bytes) -> VlmResult:
        self._load()
        import torch
        try:
            from qwen_vl_utils import process_vision_info
        except ImportError as e:
            raise RuntimeError("缺少依赖：pip install qwen-vl-utils") from e

        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        messages = [{"role": "user", "content": [
            {"type": "image", "image": image},
            {"type": "text", "text": self.PROMPT},
        ]}]
        text = self._processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        image_inputs, video_inputs = process_vision_info(messages)
        inputs = self._processor(text=[text], images=image_inputs, videos=video_inputs,
                                 padding=True, return_tensors="pt").to(self._device)

        with torch.inference_mode():
            output = self._model.generate(**inputs, max_new_tokens=self.max_new_tokens, do_sample=False)

        # 修复①：只解码新生成 token，否则 response 含 PROMPT 的 JSON 示例
        gen = output[:, inputs["input_ids"].shape[1]:]
        response = self._processor.batch_decode(gen, skip_special_tokens=True)[0]

        # 修复②：稳健提取 JSON（整体 → 字段级兜底）
        d = _extract_json(response) or _salvage(response)
        if d is not None:
            return VlmResult(
                description=str(d.get("description", "")).strip(),
                tags=[str(t).strip() for t in (d.get("tags") or []) if str(t).strip()],
                has_mosaic=bool(d.get("has_mosaic", False)),
            )
        return VlmResult(description=response.strip(), tags=[], has_mosaic=False)

    def unload(self):
        """释放显存，便于随后加载 SigLIP2 等其他模型。"""
        self._model = None
        self._processor = None
        try:
            import gc
            import torch
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


# 全局单例
_vlm_client: VlmClient | None = None


def reset_vlm_client():
    """切换 Mock/真实或释放显存时调用。"""
    global _vlm_client
    if isinstance(_vlm_client, Qwen25VlClient):
        _vlm_client.unload()
    _vlm_client = None


def get_vlm_client() -> VlmClient:
    """VLM_PROVIDER=mock|qwen|glm（默认沿用 MOCK_VLM 兼容旧行为）。"""
    global _vlm_client
    if _vlm_client is None:
        import os
        provider = (os.getenv("VLM_PROVIDER") or ("mock" if os.getenv("MOCK_VLM") else "qwen")).lower()
        if provider == "mock":
            _vlm_client = MockVlmClient()
        elif provider == "glm":
            from app.core.glm_vlm import GlmVlmClient
            _vlm_client = GlmVlmClient()
        else:
            _vlm_client = Qwen25VlClient()
    return _vlm_client