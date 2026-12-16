# scripts/diag_embedder.py
"""嵌入管线指纹自检：跑领域基线之前，先排除 SigLIP2 专属预处理陷阱。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder


def main():
    emb = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    emb._load()
    tok, ip = emb._tokenizer, emb._image_processor
    print("model:", settings.siglip_model_id)
    print("tokenizer:", type(tok).__name__, "| vocab:", tok.vocab_size,
          "← 应为 GemmaTokenizerFast / 256000，不是 SiglipTokenizer / 32000")
    print("image_processor:", type(ip).__name__, "| size:", getattr(ip, "size", None),
          "| mean:", getattr(ip, "image_mean", None), "| std:", getattr(ip, "image_std", None),
          "← mean/std 应为 0.5")

    a = tok(["A Photo of Two Cats"], padding="max_length", max_length=64,
            truncation=True, return_tensors="pt")
    b = tok(["a photo of two cats"], padding="max_length", max_length=64,
            truncation=True, return_tensors="pt")
    print("padding 长度:", a["input_ids"].shape[-1], "(应为 64)")
    print("tokenizer 自身大小写不敏感:", bool((a["input_ids"] == b["input_ids"]).all()),
          "← False 也可接受：embed_text 已显式 .lower()")

    cos = lambda x, y: float(np.dot(x, y))
    v_red = emb.embed_text("a person wearing red")
    v_blue = emb.embed_text("a person wearing blue")
    v_cats = emb.embed_text("a photo of two cats on a sofa")
    print("||v|| =", round(float(np.linalg.norm(v_red)), 6), "(应为 1.0)")
    print("text-text cos(red, blue) =", round(cos(v_red, v_blue), 4))
    print("text-text cos(red, cats) =", round(cos(v_red, v_cats), 4))
    if cos(v_red, v_blue) > 0.99:
        print("⚠ 退化指纹：相反属性查询相似度≈1，文本塔输入有问题（padding/小写/tokenizer）")
    else:
        print("PASS 管线指纹正常 → 可以跑 eval_recall.py 做领域基线")
    print("注意：SigLIP 图文绝对余弦偏低是正常现象，不要用 CLIP 的阈值直觉判断")


if __name__ == "__main__":
    main()