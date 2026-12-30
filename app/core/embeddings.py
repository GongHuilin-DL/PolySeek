# app/core/embeddings.py
"""SigLIP 2 嵌入器（入库与检索共用）。
三级降级加载策略：
  1) AutoProcessor（transformers 5.x+ 统一处理器）
  2) AutoImageProcessor + AutoTokenizer(use_fast=True)（4.49-4.52 时代的兼容写法）
  3) 显式 Siglip2ImageProcessor + GemmaTokenizerFast（任何兜底）
输出统一 L2 归一化 float32 numpy，检索按 cosine。
文本预处理：小写化 + padding 到 max_length=64（SigLIP2 训练期约定）。
"""
from __future__ import annotations

import io
import threading
from pathlib import Path

import numpy as np
from PIL import Image


class SigLIP2Embedder:
    def __init__(self, model_id: str, device: str = "auto"):
        import torch
        self._t = torch
        self.model_id = model_id
        self.device = ("cuda" if torch.cuda.is_available() else "cpu") if device == "auto" else device
        self.dtype = torch.float16 if self.device == "cuda" else torch.float32
        self._processor = None        # 统一 processor（路径 1/3）
        self._image_processor = None  # 拆分模式（路径 2）
        self._tokenizer = None
        self._model = None
        self._lock = threading.Lock()

    # ---------- 生命周期 ----------
    def _load(self):
        if self._model is not None:
            return
        from transformers import AutoModel, AutoProcessor, AutoTokenizer

        model = AutoModel.from_pretrained(self.model_id, torch_dtype=self.dtype).to(self.device).eval()

        # 路径 1：AutoProcessor（新 transformers，5.x+ 推荐）
        proc = None
        try:
            proc = AutoProcessor.from_pretrained(self.model_id)
            # 验证 tokenizer 是 Gemma 系（256k vocab），不是 v1 的 SiglipTokenizer
            tok = AutoTokenizer.from_pretrained(self.model_id, use_fast=True)
            if hasattr(proc, "tokenizer") and getattr(proc.tokenizer, "vocab_size", None) != tok.vocab_size:
                proc.tokenizer = tok   # 强制覆盖错误的 tokenizer
            # 跑一下 smoke：图片+文本都能处理
            proc(images=Image.new("RGB", (64, 64)), return_tensors="pt")
            proc(text=["test"], padding="max_length", max_length=64, truncation=True, return_tensors="pt")
        except Exception as e1:
            print(f"[embedder] AutoProcessor 降级: {type(e1).__name__}: {e1}")
            proc = None

        if proc is not None:
            self._processor = proc
        else:
            # 路径 2：拆分加载（旧 transformers）
            try:
                self._image_processor = AutoImageProcessor.from_pretrained(self.model_id)
                self._tokenizer = AutoTokenizer.from_pretrained(self.model_id, use_fast=True)
            except Exception as e2:
                print(f"[embedder] AutoImageProcessor 降级: {type(e2).__name__}: {e2}")
                # 路径 3：显式类
                from transformers import Siglip2ImageProcessor
                try:
                    from transformers import Siglip2Tokenizer as TokCls
                except ImportError:
                    from transformers import GemmaTokenizerFast as TokCls
                self._image_processor = Siglip2ImageProcessor.from_pretrained(self.model_id)
                self._tokenizer = TokCls.from_pretrained(self.model_id)
        self._model = model

    def unload(self):
        """释放显存。第 5 步 VLM 标注前由 GPU 调度器调用。"""
        with self._lock:
            self._model = None
            self._processor = None
            self._image_processor = None
            self._tokenizer = None
            if self._t.cuda.is_available():
                self._t.cuda.empty_cache()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    # ---------- 内部 ----------
    def _norm(self, feats) -> np.ndarray:
        feats = feats / feats.norm(p=2, dim=-1, keepdim=True)
        return feats.float().cpu().numpy()

    def _image_inputs(self, img: Image.Image) -> dict:
        if self._processor is not None:
            inputs = self._processor(images=img, return_tensors="pt")
        else:
            inputs = self._image_processor(images=img, return_tensors="pt")
        # 只转换浮点张量的 dtype（NaFlex 变体的整型 mask/shape 张量不能转 half）
        return {k: (v.to(self.device, dtype=self.dtype) if v.is_floating_point()
                    else v.to(self.device)) for k, v in inputs.items()}

    def _text_inputs(self, text: str) -> dict:
        if self._processor is not None:
            return self._processor(text=[text.lower()], padding="max_length", max_length=64,
                                   truncation=True, return_tensors="pt")
        return self._tokenizer([text.lower()], padding="max_length", max_length=64,
                               truncation=True, return_tensors="pt")

    # ---------- 批量推理内部实现（不带锁，调用方持有 self._lock）----------
    def _image_inputs_batch(self, imgs: list) -> dict:
        """与 _image_inputs 同一套 processor / dtype 规则，仅把单图换成图列表。"""
        if self._processor is not None:
            inputs = self._processor(images=imgs, return_tensors="pt")
        else:
            inputs = self._image_processor(images=imgs, return_tensors="pt")
        return {k: (v.to(self.device, dtype=self.dtype) if v.is_floating_point()
                    else v.to(self.device)) for k, v in inputs.items()}

    def _embed_one_unlocked(self, data: bytes) -> np.ndarray:
        """与改造前 embed_image_bytes 的锁内代码逐字等价，抽出供批量降级复用（防死锁）。"""
        img = Image.open(io.BytesIO(data)).convert("RGB")
        inputs = self._image_inputs(img)
        with self._t.inference_mode():
            feats = self._model.get_image_features(**inputs)
        return self._norm(feats)[0]

    def _embed_batch_unlocked(self, imgs: list) -> np.ndarray:
        inputs = self._image_inputs_batch(imgs)
        with self._t.inference_mode():
            feats = self._model.get_image_features(**inputs)
        return self._norm(feats)

    # ---------- 对外 API ----------
    def embed_image(self, path) -> np.ndarray:
        return self.embed_image_bytes(Path(path).read_bytes())

    def embed_image_bytes(self, data: bytes) -> np.ndarray:
        with self._lock:
            self._load()
            return self._embed_one_unlocked(data)

    def embed_images_bytes(self, data_list: list[bytes], *, verify: bool = True,
                           epsilon: float = 1e-5) -> np.ndarray:
        """批量 GPU/CPU 推理，返回 [N, dim] 的 L2 归一化 float32（与逐样本同口径）。

        * 整批只获取一次推理锁、只调用一次 get_image_features；
        * 首块做「批量 vs 逐样本」max|Δ| 校验（epsilon 默认 1e-5，已确认）；
          超阈值或批量失败 → 自动降级为逐样本推理并置 _batch_usable=False，后续批次直接降级；
        * 校验只作用于本次新入库文件：已入库资产一律跳过、绝不重算，既有向量数值不变。
        """
        if not data_list:
            return np.empty((0, 0), dtype=np.float32)
        imgs = [Image.open(io.BytesIO(d)).convert("RGB") for d in data_list]
        if not hasattr(self, "_batch_verified"):
            self._batch_verified = False
            self._batch_usable = True
        with self._lock:
            self._load()
            if not self._batch_usable:
                return np.stack([self._embed_one_unlocked(d) for d in data_list])
            try:
                out = self._embed_batch_unlocked(imgs)
            except Exception as e:
                print(f"[embedder] 批量推理失败，降级逐样本: {type(e).__name__}: {e}")
                self._batch_usable = False
                return np.stack([self._embed_one_unlocked(d) for d in data_list])
            if verify and not self._batch_verified:
                ref = np.stack([self._embed_one_unlocked(d) for d in data_list])
                delta = float(np.max(np.abs(out - ref))) if out.shape == ref.shape else float("inf")
                self._batch_verified = True
                if delta > epsilon:
                    print(f"[embedder] 批量差异 {delta:.3g} > {epsilon:.3g}，降级逐样本推理")
                    self._batch_usable = False
                    return ref
                print(f"[embedder] 批量等价性校验通过 max|Δ|={delta:.3g} <= {epsilon:.3g}")
        return out

    def embed_text(self, text: str) -> np.ndarray:
        with self._lock:
            self._load()
            inputs = self._text_inputs(text)
            inputs = {k: v.to(self.device) for k, v in inputs.items()}
            with self._t.inference_mode():
                feats = self._model.get_text_features(**inputs)
            return self._norm(feats)[0]