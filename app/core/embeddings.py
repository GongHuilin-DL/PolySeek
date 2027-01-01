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


# transformers 的 infer_channel_dimension_format 在 (1,1,3) 这类形状上会判定
# 「The channel dimension is ambiguous ... Assuming channels are the first dimension」，
# 随后 normalize 用 3 元素 RGB mean 去匹配被误判成 1 通道的图，抛
# `ValueError: mean must have 1 elements if it is an iterable, got 3`
# （日志里指向 input_data_format 参数）。真实素材库里 1x1 占位图/损坏缩略图很常见，
# 批量与逐样本两条 processor 路径都会中招，且一旦批量失败会把 _batch_usable
# 永久置 False，导致后续十几万张图全部退化成单样本推理。
# 只在「任一边 < 4」时做最小放大；正常图片走的仍是原来的逐字相同代码路径。
_MIN_SAFE_SIDE = 4

# 首块等价性校验的抽样行数：比较的是【整批前向的真实输出】与【逐样本口径】，
# 因此抽样足以发现口径差异，无需对整批每行都做一次逐样本参考推理。
# 真机日志里视频帧批 N=727，旧实现在首块就做 727 次单样本推理（纯校验开销），
# 随后又因降级对 727 张逐样本重算；改为抽样后校验代价与批大小无关。
VERIFY_SAMPLES = 8


def _verify_indices(n: int) -> list[int]:
    """确定性抽样：首 8 行 + 均匀铺开的 8 行（覆盖长批的尾部/中部）。"""
    k = min(n, VERIFY_SAMPLES)
    idx = set(range(k))
    if n > k:
        idx.update(int(round(x)) for x in np.linspace(0, n - 1, VERIFY_SAMPLES))
    return sorted(i for i in idx if 0 <= i < n)


def _prepare_image(data: bytes) -> Image.Image:
    """解码为 RGB；极小图放大到安全尺寸，避免通道维歧义（正常图零变化）。"""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    if w < _MIN_SAFE_SIDE or h < _MIN_SAFE_SIDE:
        resampling = (Image.Resampling.BILINEAR if hasattr(Image, "Resampling")
                      else Image.BILINEAR)
        img = img.resize((max(w, _MIN_SAFE_SIDE), max(h, _MIN_SAFE_SIDE)), resampling)
    return img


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
        img = _prepare_image(data)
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

    def _batch_delta(self, out: np.ndarray, ref: np.ndarray) -> tuple[float, float]:
        """批量 vs 逐样本等价性：元素最大偏差 + L2 归一化后的 cosine 相似度。

        两边都是 [N, dim] 的 L2 归一化 fp32，因此逐行点积即 cosine；
        cosine 偏差直接反映「入库向量与检索 query 不同口径」的检索风险，
        比单看 max|Δ| 更能说明问题（delta ~7e-4 对应 cosine 偏差 ~1e-4 量级）。
        """
        if out.shape != ref.shape:
            return float("inf"), -1.0
        delta = float(np.max(np.abs(out - ref)))
        cos = float(np.mean(np.sum(out * ref, axis=1)))
        # fp16→fp32 归一化后逐行点积可能略超 1（真机日志出现过 1.000013），
        # 裁剪到合法 cosine 域，避免诊断读数被误判为"数据异常"。
        return delta, round(float(np.clip(cos, -1.0, 1.0)), 8)

    def _batch_diag(self, delta: float, cos: float, epsilon: float, n: int):
        """校验未通过时的分级诊断：说明后果与禁止的「提速」捷径。"""
        self._last_batch_delta = delta
        self._last_batch_cosine = cos
        print(f"[embedder] 批量等价性校验未通过: max|Δ|={delta:.3g} > {epsilon:.3g}, "
              f"batch-vs-single cosine={cos:.6f}, N={n}, "
              f"sampled={getattr(self, '_last_verify_samples', 0)}, "
              f"dtype={getattr(self, 'dtype', '?')}, "
              f"device={getattr(self, 'device', '?')}")
        print("[embedder] 判定: 批量 processor 口径与逐样本不一致（或 fp16 批量"
              "kernel 数值噪声）；已按设计回退逐样本，即与 embed_image_bytes / "
              "检索 query 完全同口径，入库向量数值正确，但本次进程吞吐下降。")
        print("[embedder] 注意: 不要用 --no-verify-batch 或放大 --verify-epsilon 来"
              "提速——那会把与检索 query 不同口径的向量写入库，造成系统性 cosine 偏差。")

    def embed_images_bytes(self, data_list: list[bytes], *, verify: bool = True,
                           epsilon: float = 1e-5, recheck_every: int = 0) -> np.ndarray:
        """批量 GPU/CPU 推理，返回 [N, dim] 的 L2 归一化 float32（与逐样本同口径）。

        * 整批只获取一次推理锁、只调用一次 get_image_features；
        * 首块做「批量 vs 逐样本」max|Δ| 校验（epsilon 默认 1e-5）；
          超阈值或批量失败 → 自动降级为逐样本推理并置 _batch_usable=False，后续批次直接降级；
        * 校验只作用于本次新入库文件：已入库资产一律跳过、绝不重算，既有向量数值不变；
        * recheck_every=N（默认 0=关闭）：降级后每 N 次调用做一次**实测等价性**复检，
          通过才恢复批量。复检是完整比较而非放宽阈值，等价性由该批数据自己证明。
        """
        if not data_list:
            return np.empty((0, 0), dtype=np.float32)
        imgs = [_prepare_image(d) for d in data_list]
        if not hasattr(self, "_batch_verified"):
            self._batch_verified = False
            self._batch_usable = True
            self._batch_calls = 0
        # getattr 容错：verify_round 等验证脚本会手动注入 _batch_* 属性绕过初始化
        self._batch_calls = getattr(self, "_batch_calls", 0) + 1
        with self._lock:
            self._load()
            if not self._batch_usable:
                # 可选复检：不改变默认语义（recheck_every=0 时与旧版逐字相同）
                if (recheck_every > 0 and self._batch_calls % int(recheck_every) == 0
                        and verify):
                    try:
                        probe = self._embed_batch_unlocked(imgs)
                        idx = _verify_indices(len(data_list))
                        ref = np.stack([self._embed_one_unlocked(data_list[i]) for i in idx])
                        delta, cos = self._batch_delta(probe[idx], ref)
                        if delta <= epsilon:
                            self._batch_usable = True
                            print(f"[embedder] 批量等价性复检通过 max|Δ|={delta:.3g}, "
                                  f"恢复批量推理")
                            return probe
                    except Exception as e:
                        print(f"[embedder] 批量复检异常，保持逐样本: "
                              f"{type(e).__name__}: {e}")
                return np.stack([self._embed_one_unlocked(d) for d in data_list])
            try:
                out = self._embed_batch_unlocked(imgs)
            except Exception as e:
                print(f"[embedder] 批量推理失败，降级逐样本: {type(e).__name__}: {e}")
                self._batch_usable = False
                return np.stack([self._embed_one_unlocked(d) for d in data_list])
            if verify and not self._batch_verified:
                # ★ 抽样比对：out 已是一次整批前向的真实输出，只抽样若干行做
                #   逐样本参考即可判定「批量 processor 口径是否与检索 query 一致」。
                #   旧实现在此对整批每行都做一次单样本推理，视频帧批 N=727 时
                #   光校验就是 727 次前向，随后降级又重算 727 次，造成明显卡顿。
                idx = _verify_indices(len(data_list))
                ref = np.stack([self._embed_one_unlocked(data_list[i]) for i in idx])
                delta, cos = self._batch_delta(out[idx], ref)
                self._batch_verified = True
                self._last_verify_samples = len(idx)
                if delta > epsilon:
                    self._batch_diag(delta, cos, epsilon, len(data_list))
                    self._batch_usable = False
                    # 正确性优先：降级时整批逐样本重算（抽样结果不拼进返回，
                    # 避免混合两种口径）。失败口径与 embed_image_bytes 完全一致。
                    return np.stack([self._embed_one_unlocked(d) for d in data_list])
                print(f"[embedder] 批量等价性校验通过 max|Δ|={delta:.3g} <= {epsilon:.3g}"
                      f"（抽样 {len(idx)}/{len(data_list)} 行）")
        return out

    def embed_text(self, text: str) -> np.ndarray:
        with self._lock:
            self._load()
            inputs = self._text_inputs(text)
            inputs = {k: v.to(self.device) for k, v in inputs.items()}
            with self._t.inference_mode():
                feats = self._model.get_text_features(**inputs)
            return self._norm(feats)[0]