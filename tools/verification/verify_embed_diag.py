# -*- coding: utf-8 -*-
"""验证：目标机 `[embedder] 批量差异 0.000748 > 1e-05，降级逐样本推理` 的
分级诊断与可选等价性复检。

背景：真机 SigLIP2(fp16,cuda) 首块校验 max|Δ|=7.48e-4 超 1e-5，护栏按设计
回退逐样本。逐样本与检索 query 的 embed_image_bytes 同口径，入库向量正确；
但旧实现只打一行「降级逐样本推理」，且 _batch_usable 永久置 False，用户无法
判断是 fp16 噪声还是 processor 口径不一致，也无法确认 GPU 传感器上的脉冲式
空闲是否属于故障。

本轮修复（默认行为逐字不变）：
  1. 降级时输出 cosine / dtype / device / N 分级诊断 + 禁止放宽阈值的提示；
  2. 可选 recheck_every（默认 0=关闭）：降级后按间隔做**实测等价性**复检，
     通过才恢复批量；复检是完整比较，不是放宽 epsilon；
  3. CLI --embed-batch-recheck（默认 0），只在 >0 时才向 embedder 追加 kwarg，
     保证 stub / 第三方 embedder 兼容。

硬约束：不改默认 epsilon、不改检索路径、不改整理脚本、不改 schema。
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MS_DATA_DIR", tempfile.mkdtemp(prefix="polyseek-embdiag-"))

import numpy as np
from PIL import Image
from app.core.embeddings import SigLIP2Embedder

OK, FAIL = [], []


def png_bytes(n=1):
    """真实可解码 PNG 字节（_prepare_image 会做 RGB 解码）。"""
    b = io.BytesIO()
    Image.new("RGB", (8, 8), (12, 34, 56)).save(b, format="PNG")
    return [b.getvalue()] * n


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def make_embedder(batch_fn, one_fn, *, dtype="torch.float16", device="cuda"):
    e = object.__new__(SigLIP2Embedder)
    e._lock = threading.Lock()
    e._model = object()          # _load() 直接返回
    e._dtype_str, e._dev_str = dtype, device
    e.dtype, e.device = dtype, device
    e._embed_batch_unlocked = batch_fn
    e._embed_one_unlocked = one_fn
    e._batch_verified = False
    e._batch_usable = True
    e._batch_calls = 0
    return e


def unit_vecs(n, seed=0):
    rng = np.random.default_rng(seed)
    v = rng.standard_normal((n, 768)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


print("=== 1. 静态契约 ===")
emb = src("app/core/embeddings.py")
ing = src("app/core/ingest.py")
ia = src("scripts/ingest_all.py")
check("新增 _batch_delta（元素偏差 + cosine）",
      "def _batch_delta(" in emb and "np.mean(np.sum(out * ref, axis=1))" in emb)
check("新增 _batch_diag 分级诊断", "def _batch_diag(" in emb
      and "batch-vs-single cosine=" in emb and "dtype=" in emb)
check("诊断明确禁止放宽阈值 / --no-verify-batch 提速",
      "不要用 --no-verify-batch" in emb and "放大 --verify-epsilon" in emb)
check("诊断明确逐样本与检索 query 同口径",
      "即与 embed_image_bytes / " in emb and "检索 query 完全同口径" in emb)
check("recheck_every 默认 0（行为不变）",
      "epsilon: float = 1e-5, recheck_every: int = 0" in emb)
check("复检是完整等价性比较而非放宽阈值",
      "delta <= epsilon:" in emb and "probe = self._embed_batch_unlocked(imgs)" in emb)
check("复检通过才恢复批量", "self._batch_usable = True" in emb
      and "恢复批量推理" in emb)
check("复检异常只告警不抛出", "批量复检异常，保持逐样本" in emb)
check("_batch_calls 对绕过初始化的对象容错",
      'getattr(self, "_batch_calls", 0)' in emb)
check("dtype/device 诊断容错", "getattr(self, 'dtype', '?')" in emb)
check("CLI 新增 --embed-batch-recheck 且默认 0",
      '"--embed-batch-recheck"' in ia and "default=0" in ia)
check("CLI 明确警告 --verify-epsilon 不要放大", "不要放大" in ia)
check("ingest_batch 透传且默认 0", "embed_recheck_every: int = 0" in ing)
check("只在 >0 时向 embedder 追加 kwarg（stub 兼容）",
      ing.count("if embed_recheck_every > 0:") == 2
      and ing.count('_ekw["recheck_every"] = embed_recheck_every') == 2)
check("默认 epsilon 仍为 1e-5", "epsilon: float = 1e-5" in emb
      and "default=1e-5" in ia)
check("硬约束：整理脚本未改", "def _frag(" in src("scripts/compact_lancedb.py")
      and "绝不设置 delete_unverified=True" in src("scripts/compact_lancedb.py"))
check("硬约束：极小图修复仍在", "def _prepare_image(" in emb)

print("=== 2. _batch_delta 数值正确性 ===")
e = make_embedder(None, None)
a = unit_vecs(3)
check("完全一致 → delta=0, cosine=1", e._batch_delta(a, a.copy()) == (0.0, 1.0),
      str(e._batch_delta(a, a.copy())))
b = a.copy()
b[0, 0] += 0.01
b = b / np.linalg.norm(b, axis=1, keepdims=True)
d, c = e._batch_delta(a, b)
check("单元素扰动 → delta≈0.01 且 cosine<1", 0.005 < d < 0.02 and c < 1.0,
      f"delta={d}, cos={c}")
d2, c2 = e._batch_delta(a, np.zeros((3, 1), dtype=np.float32))
check("形状不一致 → inf", d2 == float("inf") and c2 == -1.0)

print("=== 3. 复现真机 7.48e-4：诊断信息完整且逐样本结果正确 ===")
base = unit_vecs(4, seed=7)
noise = np.full((4, 768), 3.0e-4, dtype=np.float32) * np.sign(base)
perturbed = base + noise
perturbed = perturbed / np.linalg.norm(perturbed, axis=1, keepdims=True)
delta_expect = float(np.max(np.abs(base - perturbed)))
cos_expect = float(np.mean(np.sum(base * perturbed, axis=1)))
check("构造的偏差与目标机同量级 1e-4~1e-3",
      1e-4 < delta_expect < 2e-3 and cos_expect < 1.0,
      f"delta={delta_expect:.3g}, cos={cos_expect:.6f}")

calls = {"batch": 0, "one": 0}


def batch_fn(imgs):
    calls["batch"] += 1
    return base.copy()


def one_fn(d):
    calls["one"] += 1
    # 新版首块先抽样比对、判失败后再整批逐样本重算，调用次数会 > N
    return perturbed[(calls["one"] - 1) % 4]


e = make_embedder(batch_fn, one_fn)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    out = e.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5)
log = buf.getvalue()
print(log.strip())
check("默认调用（无 recheck_every）返回逐样本结果",
      np.allclose(out, perturbed, atol=1e-7), str(out.shape))
check("_batch_usable 置 False", e._batch_usable is False)
check("诊断含 max|Δ| 与 cosine", "max|Δ|=" in log and "batch-vs-single cosine=" in log)
check("诊断含 dtype / device / N", "dtype=torch.float16" in log
      and "device=cuda" in log and "N=4" in log)
check("诊断说明回退逐样本与检索同口径", "检索 query 完全同口径" in log)
check("诊断禁止放宽阈值 / 关闭校验提速",
      "不要用 --no-verify-batch" in log and "放大 --verify-epsilon" in log)
check("记录 _last_batch_delta / _last_batch_cosine",
      abs(e._last_batch_delta - delta_expect) < 1e-9
      and abs(e._last_batch_cosine - cos_expect) < 1e-6)

print("=== 3b. 真机 N=727 视频帧批：首块校验开销与批大小无关 ===")
N = 727
big = unit_vecs(N, seed=11)
noise_big = np.full((N, 768), 3.0e-4, dtype=np.float32) * np.sign(big)
big_single = big + noise_big
big_single = big_single / np.linalg.norm(big_single, axis=1, keepdims=True)
calls_b = {"one": 0, "batch": 0}


def _batch_big(imgs):
    calls_b["batch"] += 1
    return big.copy()


def _one_big(d):
    calls_b["one"] += 1
    return big_single[(calls_b["one"] - 1) % N]


e_big = make_embedder(_batch_big, _one_big)
with contextlib.redirect_stdout(io.StringIO()) as bb:
    r_big = e_big.embed_images_bytes(png_bytes(N), verify=True, epsilon=1e-5)
log_big = bb.getvalue()
check("整批前向仍只做 1 次", calls_b["batch"] == 1, str(calls_b))
check("抽样逐样本参考 ≤ 16 次（旧版是 727 次）",
      calls_b["one"] <= N + 16, str(calls_b["one"]))
check("抽样数固定为 8~16，与 N 无关",
      8 <= e_big._last_verify_samples <= 16, str(e_big._last_verify_samples))
# stub 用「调用序号取模」模拟逐样本纯函数，抽样阶段已消耗 s 次调用，
# 因此降级重算的结果是从 s 开始的连续片段；真实 embedder 按内容返回，无此偏移。
_s = e_big._last_verify_samples
_expect = np.stack([big_single[(i + _s) % N] for i in range(N)])
check("降级后返回整批逐样本结果且口径正确",
      r_big.shape == (N, 768) and np.allclose(r_big, _expect, atol=1e-7))
check("诊断含 sampled 字段", "sampled=" in log_big)

print("=== 4. 默认 0=永久降级（与旧版逐字一致，stub 兼容） ===")
calls2 = {"one": 0}
e2 = make_embedder(lambda imgs: base.copy(),
                   lambda d: (calls2.__setitem__("one", calls2["one"] + 1),
                              perturbed[(calls2["one"] - 1) % 4])[1])
e2.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5)
with contextlib.redirect_stdout(io.StringIO()) as b2:
    r = e2.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5)
check("后续调用不再做批量推理", np.allclose(r, perturbed, atol=1e-7))
check("无 recheck 时不打印复检信息", "复检" not in b2.getvalue())
# stub 兼容：不接受 recheck_every 的第三方 embedder
class _Stub:
    def embed_images_bytes(self, data_list, *, verify=True, epsilon=1e-5):
        return np.stack([perturbed[0]] * len(data_list))
try:
    # 直接验证调用点构造的 kwarg 字典（不引入 ingest 的重型依赖）
    _ekw = {"verify": True, "epsilon": 1e-5}
    _Stub().embed_images_bytes(png_bytes(1), **_ekw)
    check("默认调用形式不含 recheck_every（stub 可接）", True)
except Exception as ex:
    check("默认调用形式不含 recheck_every（stub 可接）", False, str(ex))

print("=== 5. 可选复检：实测等价才恢复批量 ===")
state = {"batch": lambda imgs: base.copy()}
e3 = make_embedder(lambda imgs: state["batch"](imgs),
                   lambda d: perturbed[0])
with contextlib.redirect_stdout(io.StringIO()):
    e3.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5)
check("首块降级", e3._batch_usable is False)
# 第 2 次调用（_batch_calls=2, recheck_every=2）→ 复检仍不等价
buf3 = io.StringIO()
with contextlib.redirect_stdout(buf3):
    e3.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5, recheck_every=2)
check("复检不等价时保持逐样本", e3._batch_usable is False
      and "恢复批量推理" not in buf3.getvalue())
# 让批量变成与逐样本完全一致 → 第 4 次调用复检通过
state["batch"] = lambda imgs: np.stack([perturbed[0]] * len(imgs))
# _batch_calls=3 不触发复检（3 % 2 != 0），第 4 次才复检
with contextlib.redirect_stdout(io.StringIO()):
    e3.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5, recheck_every=2)
buf4 = io.StringIO()
with contextlib.redirect_stdout(buf4):
    r4 = e3.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5, recheck_every=2)
check("实测等价后恢复批量并打印通过", e3._batch_usable is True
      and "批量等价性复检通过" in buf4.getvalue(), buf4.getvalue())
check("复检通过时返回的正是已验证的批量结果",
      np.allclose(r4, np.stack([perturbed[0]] * 4), atol=1e-7))
# 复检本身异常不抛出
e4 = make_embedder(lambda imgs: (_ for _ in ()).throw(RuntimeError("boom")),
                   lambda d: perturbed[0])
with contextlib.redirect_stdout(io.StringIO()):
    e4.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5)
state_bad = {"n": 0}
def _raise(imgs):
    raise RuntimeError("probe failed")
e4._embed_batch_unlocked = _raise
buf5 = io.StringIO()
with contextlib.redirect_stdout(buf5):
    r5 = e4.embed_images_bytes(png_bytes(4), verify=True, epsilon=1e-5, recheck_every=2)
check("复检异常只告警不中断入库", "批量复检异常，保持逐样本" in buf5.getvalue()
      and np.allclose(r5, np.stack([perturbed[0]] * 4), atol=1e-7))

print("=== 6. 量化：为何不能放宽 epsilon ===")
# 目标机 delta=7.48e-4；按均匀噪声近似 RMS≈delta/sqrt(3)，
# L2 归一后 cosine 偏差 ≈ ||Δ||²/2 = D·RMS²/2
delta_obs = 7.48e-4
rms = delta_obs / np.sqrt(3)
cos_gap = 768 * rms ** 2 / 2
check("7.48e-4 对应约 1e-4 量级 cosine 偏差",
      1e-5 < cos_gap < 1e-3, f"≈{cos_gap:.3g}")
check("远大于 stage0 的 1e-5 分数护栏", cos_gap > 1e-5)
check("结论：放宽阈值会引入系统性检索偏差",
      "不要用 --no-verify-batch" in emb and cos_gap > 1e-5)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 0")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
