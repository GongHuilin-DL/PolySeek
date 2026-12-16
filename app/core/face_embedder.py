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
            use_cuda = False
            if self.ctx_id == "auto" or self.ctx_id == 0:
                try:
                    import onnxruntime
                    providers = onnxruntime.get_available_providers()
                    use_cuda = "CUDAExecutionProvider" in providers
                    if use_cuda:
                        try:
                            import onnxruntime as ort
                            ort.InferenceSession([], providers=['CUDAExecutionProvider'])
                        except Exception:
                            use_cuda = False
                except Exception:
                    use_cuda = False

            if use_cuda:
                providers = ['CUDAExecutionProvider', 'CPUExecutionProvider']
                ctx_id = 0 if self.ctx_id == "auto" else self.ctx_id
            else:
                providers = ['CPUExecutionProvider']
                ctx_id = -1

            app = FaceAnalysis(
                name=self.model_name,
                allowed_modules=["detection", "recognition"],
                providers=providers
            )
            app.prepare(ctx_id=ctx_id, det_size=(self.det_size, self.det_size))
            self._app = app

    def detect_faces(self, img_bytes: bytes) -> list:
        """检测图片中的所有人脸，返回 [(embedding, bbox, score), ...]"""
        with self._lock:
            self._load()
            img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            
            # 🚀 性能优化：限制最大边长，大幅加速检测（1024px 足够人脸特征提取）
            max_side = 1024
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                
            img_array = np.array(img)
            faces = self._app.get(img_array)
            results = []
            for face in faces:
                if face.det_score >= self.min_det_score:
                    embedding = face.normed_embedding  # 已 L2 归一化的 512 维
                    bbox = face.bbox.tolist()          # [x1, y1, x2, y2]
                    results.append((embedding, bbox, float(face.det_score)))
            return results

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