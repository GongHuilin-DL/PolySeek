# PolySeek LanceDB 原地整理：性能评估对比

- 整理前: `stage0_full.json`（72 组配置）
- 整理后: `stage0_after.json`（72 组配置）

## 1. 碎片与规模

| 指标 | 整理前 | 整理后 |
|---|---:|---:|
| table_version | 223726 | 224151 |
| version_count | 223726 | 48 |
| total_fragments | 64637 | 31 |
| total_data_files | 64637 | 31 |
| total_deletion_files | 2 | 0 |
| 快照行数 | 149176 | 162761 |

## 2. 全配置均值对比

| 指标 | 整理前 | 整理后 | 变化 |
|---|---:|---:|---:|
| lance_ms.p50（Lance 原路径单次查询） | 23131.7 | 406.425 | 0.018× |
| gemm_ms.p50（GEMM 每查询摊薄） | 83.4609 | 71.0899 | 0.852× |
| candidate_ms（标量列候选成本） | 20391 | 75.8403 | 0.004× |
| candidate_detail.ids_only_ms | 30500.3 | 365.131 | 0.012× |
| speedup_total（内核口径） | 561.289 | 9.23821 | 0.016× |
| speedup_end_to_end_conservative | 1.13826 | 2.61238 | 2.295× |
| speedup_end_to_end_shared_candidates | 8.85212 | 6.15721 | 0.696× |
| speedup_resident_cache_hot | ? | ? | — |
| recall@k | 1 | 0.998854 | 0.999× |
| rrf_set_agreement | 1 | 1 | 1.000× |
| score_max_abs_diff | 3.79583e-07 | 3.54167e-07 | 0.933× |

## 3. 代表性配置（k=100, B=8）

| 过滤组 | lance p50 前→后 | gemm/query 前→后 | 端到端保守 前→后 | 位图复用 前→后 |
|---|---:|---:|---:|---:|
| none | 22463.29 → 227.81 | 23.65 → 5.53 | 1.113 → 5.39 | 8.837 → 18.51 |
| media_image | 23182.33 → 397.06 | 24.60 → 25.74 | 1.124 → 1.492 | 8.919 → 7.075 |
| mosaic_false | 22830.21 → 231.13 | 23.99 → 25.94 | 1.103 → 6.136 | 8.749 → 15.37 |
| duration_gte | 22175.22 → 317.77 | 25.16 → 23.01 | 1.108 → 2.095 | 8.787 → 7.801 |

## 4. 正确性护栏（整理后必须全部满足）

- `score_max_abs_diff < 1e-5`: ✓
- 非退化配置 `recall@k = 1.0`: ✗ 15 组
- `rrf_set_agreement = 1.0`: ✓

## 6. 判读要点

1. 以 `speedup_end_to_end_*`（含候选获取）而非 `speedup_total`（纯内核）定结论；
2. `speedup_resident_cache_hot` 只在缓存未失效期间成立，库持续写入时会反复付冷启动成本；
3. 若整理后 `lance_ms.p50` 未数量级下降，先复查 `total_fragments` 是否真的骤降；
4. 阶段 1（CPU GEMM 后端）立项要求：整理后端到端 P95 相对 Lance 原路径有稳定收益，
   且第 4 节三条护栏全部通过；否则继续推迟。
