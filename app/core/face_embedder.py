# app/core/face_embedder.py
"""buffalo_l 人脸嵌入器（InsightFace）。
检测+识别一体：ArcFace w600k_r50 输出 512 维 normed_embedding（已 L2 归一化）。
懒加载 + 推理锁；providers 自动选择：CUDA 可用用 GPU，否则回退 CPU。
"""
from __future__ import annotations

import io
import threading
import numpy as np
from PIL import Image


class NoFaceDetectedError(ValueError):
    """查询图中未检测到人脸。由 FaceChannel 透传 → router 返回 400，不吞成空结果。
    
    注意：异常类只有这一个定义点（适配器侧）。
    face.py 必须 from app.core.face_embedder import NoFaceDetectedError。
    """


class FaceEmbedder:
    def __init__(self, model_name="buffalo_l", ctx_id="auto", det_size=640, min_det_score=0.5):
        self.model_name = model_name
        self.det_size = det_size
        self.min_det_score = min_det_score
        self.ctx_id = ctx_id
        self._app = None
        self._lock = threading.Lock()

    def _load(self):
        if self._app is None:
            from insightface.app import FaceAnalysis
            from app.core.ort_runtime import resolve_providers

            # GPU 优先 / CPU 兜底：判据是 CUDA EP 是否注册 + 真实 session 冒烟，
            # 见 ort_runtime.py。旧版用「空模型构造 session」做探针必抛 TypeError，
            # 被吞异常后恒判 CPU —— 这是装了 onnxruntime-gpu 仍走 CPU 的根因。
            plan = resolve_providers(self.ctx_id)
            self._plan = plan
            print(f"[face] {plan.reason}", flush=True)

            kwargs = dict(name=self.model_name,
                          allowed_modules=["detection", "recognition"],
                          providers=plan.providers)
            if plan.provider_options is not None:
                kwargs["provider_options"] = plan.provider_options
            app = FaceAnalysis(**kwargs)
            # ctx_id 必须 >=0 才不会被 insightface 内部 set_providers(['CPU']) 打回 CPU
            app.prepare(ctx_id=plan.ctx_id, det_size=(self.det_size, self.det_size))
            self._app = app

    def execution_info(self) -> dict:
        """给 lifespan / doctor 用：回执「实际生效」的 EP，而非只报计划值。"""
        info = {"plan": getattr(self, "_plan", None), "sessions": {}}
        app = self._app
        if app is None:
            return info
        for task, model in (getattr(app, "models", None) or {}).items():
            sess = getattr(model, "session", None)
            if sess is not None and hasattr(sess, "get_providers"):
                try:
                    info["sessions"][task] = list(sess.get_providers())
                except Exception:
                    pass
        return info

    @staticmethod
    def _prepare_face_image(img_bytes: bytes) -> "np.ndarray":
        """与改造前 detect_faces 锁内的图像准备逐字等价（可并行、释放 GIL）。"""
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")

        # 🚀 性能优化：限制最大边长，大幅加速检测（1024px 足够人脸特征提取）
        max_side = 1024
        if max(img.size) > max_side:
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

        return np.array(img)

    def _detect_unlocked(self, img_array: "np.ndarray") -> list:
        """不带锁的推理部分；调用方持有 self._lock，保证与 detect_faces 位级一致。"""
        faces = self._app.get(img_array)
        results = []
        for face in faces:
            if face.det_score >= self.min_det_score:
                embedding = face.normed_embedding  # 已 L2 归一化的 512 维
                bbox = face.bbox.tolist()          # [x1, y1, x2, y2]
                results.append((embedding, bbox, float(face.det_score)))
        return results

    def detect_faces(self, img_bytes: bytes) -> list:
        """检测图片中的所有人脸，返回 [(embedding, bbox, score), ...]"""
        with self._lock:
            self._load()
            return self._detect_unlocked(self._prepare_face_image(img_bytes))

    def detect_faces_many(self, data_list: list[bytes], *, max_workers: int | None = None) -> list[list]:
        """批量人脸检测：并行准备图像，锁内逐图推理（不改推理数值 / bbox / 检测分）。

        InsightFace FaceAnalysis.get() 是逐图接口，拼 ONNX batch 会改变检测数值；
        因此只并行化「解码 + thumbnail + np.array」，推理仍在同一把锁内逐图调用，
        结果按输入顺序返回（保序）。每张图的推理输入与 detect_faces 逐字节相同。
        """
        if not data_list:
            return []
        from concurrent.futures import ThreadPoolExecutor
        workers = max_workers or min(8, max(1, len(data_list)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            arrays = list(ex.map(self._prepare_face_image, data_list))
        with self._lock:
            self._load()
            return [self._detect_unlocked(a) for a in arrays]

    def embed_query_faces(self, img_bytes: bytes, pick: str = "largest") -> list:
        """查询侧人脸探针（端口对齐 FaceChannel.run）。
        
        Args:
            img_bytes: 查询图片原始字节
            pick: "largest" → 只返回面积最大的人脸（1 个探针）
                  "all"     → 返回全部人脸（多探针，通道侧按 face_id 取 max）
        Returns:
            list[(embedding: np.ndarray, bbox, score)]
        Raises:
            NoFaceDetectedError: 未检测到任何人脸
        """
        faces = self.detect_faces(img_bytes)
        if not faces:
            raise NoFaceDetectedError("查询图中未检测到人脸")
        if pick == "largest":
            # bbox = [x1, y1, x2, y2]，面积 = (x2-x1) * (y2-y1)
            ordered = sorted(faces,
                             key=lambda f: (f[1][2] - f[1][0]) * (f[1][3] - f[1][1]),
                             reverse=True)
            return [ordered[0]]
        return faces

    def embed_image_bytes(self, img_bytes: bytes) -> np.ndarray:
        """返回检测分数最高人脸的 512 维嵌入（已归一化）。无脸抛 NoFaceDetectedError。"""
        faces = self.detect_faces(img_bytes)
        if not faces:
            raise NoFaceDetectedError("图片中未检测到人脸")
        return max(faces, key=lambda x: x[2])[0]