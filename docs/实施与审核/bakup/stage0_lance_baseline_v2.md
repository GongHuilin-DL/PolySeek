(animatediff) H:\project\media-search>python tools/verification/stage0_lance_baseline.py --out stage0_baseline.json
==============================================================================
PolySeek 阶段 0 基准：真实 Lance 原路径 vs CPU 批量 GEMM
==============================================================================
快照: N=149176 D=768 | 458.27 MB / 437.04 MiB | table_version=223726
数据目录: MS_DATA_DIR → H:\project\media-search\data-a
库向量原始范数: min=0.999501 max=1.000507 max|dev-1|=0.000507  (快照已归一化)
环境: Python 3.10.22 | numpy 1.26.4 | Windows AMD64
表碎片: table_version=223726 version_count=223726 fragments=64637 data_files=64637 deletion_files=2
⚠️  高碎片告警：fragment 数 > 100，Lance 暴力扫描耗时主要来自 fragment/deletion 调度而非 cosine 计算；建议先 optimize() 再取 Ground Truth。

--- 过滤组 none | where=is_searchable = true | 候选 149176/149176 (100.0%) | candidate_ms(scalar)=21117.2 ids_only=80401.8
  k=100   B=1   lance=22159.05ms gemm/query=   80.38ms ×内核283.048 ×端到端1.049   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=8   lance=22159.05ms gemm/query=   27.55ms ×内核806.633 ×端到端1.051   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07

--- 过滤组 media_image | where=is_searchable = true AND media_type = 'image' | 候选 84629/149176 (56.7%) | candidate_ms(scalar)=20715.8 ids_only=20934.7
  k=100   B=1   lance=23473.19ms gemm/query=   75.41ms ×内核299.034 ×端到端1.138   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=8   lance=23473.19ms gemm/query=   26.30ms ×内核899.863 ×端到端1.141   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07

--- 过滤组 mosaic_false | where=is_searchable = true AND has_mosaic = false | 候选 149176/149176 (100.0%) | candidate_ms(scalar)=20783.9 ids_only=20425.3
  k=100   B=1   lance=23275.06ms gemm/query=   44.99ms ×内核445.2   ×端到端1.112   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=8   lance=23275.06ms gemm/query=   24.87ms ×内核932.002 ×端到端1.114   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07

==============================================================================
✓ 结果已写入 H:\project\media-search\stage0_baseline.json
说明：Lance 原路径为 Ground Truth；CPU GEMM 为阶段 1 后端的等价性对照。
口径：speedup_total 为内核对比（不含候选获取）；
      candidate_ms 采用列裁剪后的 scalar_ms（真实 ScalarColumnCache 成本），
      不再是 to_list() 全列物化；--measure-full 可额外测旧口径对照。
      speedup_end_to_end_conservative 已在 GEMM 侧补上 candidate_ms×查询数。
      degenerate_k_ge_candidates=true 时 Recall=1 属退化结果，无正确性含义。
GPU / Hybrid 结论需在阶段 2/3 用同一套指标补齐，不得跨机外推。

(animatediff) H:\project\media-search>python tools/verification/stage0_lance_baseline.py --out stage0_full.json --full
==============================================================================
PolySeek 阶段 0 基准：真实 Lance 原路径 vs CPU 批量 GEMM
==============================================================================
快照: N=149176 D=768 | 458.27 MB / 437.04 MiB | table_version=223726
数据目录: MS_DATA_DIR → H:\project\media-search\data-a
库向量原始范数: min=0.999501 max=1.000507 max|dev-1|=0.000507  (快照已归一化)
环境: Python 3.10.22 | numpy 1.26.4 | Windows AMD64
表碎片: table_version=223726 version_count=223726 fragments=64637 data_files=64637 deletion_files=2
⚠️  高碎片告警：fragment 数 > 100，Lance 暴力扫描耗时主要来自 fragment/deletion 调度而非 cosine 计算；建议先 optimize() 再取 Ground Truth。

--- 过滤组 none | where=is_searchable = true | 候选 149176/149176 (100.0%) | candidate_ms(scalar)=20666.6 ids_only=79569.0
  k=10    B=1   lance=22223.69ms gemm/query=   62.09ms ×内核359.858 ×端到端1.075   Recall=1.00000 RRF=1.0000 Δscore=8.30e-07
  k=10    B=4   lance=22223.69ms gemm/query=   34.08ms ×内核653.848 ×端到端1.076   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=10    B=8   lance=22223.69ms gemm/query=   25.82ms ×内核863.041 ×端到端1.077   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=1   lance=22463.29ms gemm/query=   56.42ms ×内核421.908 ×端到端1.112   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=4   lance=22463.29ms gemm/query=   34.00ms ×内核677.572 ×端到端1.113   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=8   lance=22463.29ms gemm/query=   23.65ms ×内核973.994 ×端到端1.113   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=1000  B=1   lance=22364.45ms gemm/query=   67.02ms ×内核319.781 ×端到端1.081   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=1000  B=4   lance=22364.45ms gemm/query=   58.03ms ×内核386.41  ×端到端1.082   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=1000  B=8   lance=22364.45ms gemm/query=   71.68ms ×内核312.81  ×端到端1.081   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=10000 B=1   lance=24482.18ms gemm/query=  308.91ms ×内核77.555  ×端到端1.184   Recall=1.00000 RRF=1.0000 Δscore=1.01e-06
  k=10000 B=4   lance=24482.18ms gemm/query=  280.57ms ×内核88.564  ×端到端1.186   Recall=1.00000 RRF=1.0000 Δscore=5.40e-07
  k=10000 B=8   lance=24482.18ms gemm/query=  308.74ms ×内核80.484  ×端到端1.185   Recall=1.00000 RRF=1.0000 Δscore=5.40e-07

--- 过滤组 media_image | where=is_searchable = true AND media_type = 'image' | 候选 84629/149176 (56.7%) | candidate_ms(scalar)=20614.4 ids_only=20553.5
  k=10    B=1   lance=22992.01ms gemm/query=   64.45ms ×内核342.094 ×端到端1.114   Recall=1.00000 RRF=1.0000 Δscore=6.60e-07
  k=10    B=4   lance=22992.01ms gemm/query=   31.12ms ×内核740.527 ×端到端1.116   Recall=1.00000 RRF=1.0000 Δscore=2.40e-07
  k=10    B=8   lance=22992.01ms gemm/query=   20.68ms ×内核1114.452 ×端到端1.117   Recall=1.00000 RRF=1.0000 Δscore=2.40e-07
  k=100   B=1   lance=23182.33ms gemm/query=   40.51ms ×内核559.389 ×端到端1.123   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=4   lance=23182.33ms gemm/query=   34.29ms ×内核676.579 ×端到端1.124   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=8   lance=23182.33ms gemm/query=   24.60ms ×内核943.084 ×端到端1.124   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=1000  B=1   lance=23436.26ms gemm/query=   94.11ms ×内核250.503 ×端到端1.131   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=1000  B=4   lance=23436.26ms gemm/query=   53.87ms ×内核434.83  ×端到端1.133   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=1000  B=8   lance=23436.26ms gemm/query=   70.65ms ×内核331.521 ×端到端1.132   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=10000 B=1   lance=26073.53ms gemm/query=  303.64ms ×内核76.736  ×端到端1.243   Recall=1.00000 RRF=1.0000 Δscore=9.50e-07
  k=10000 B=4   lance=26073.53ms gemm/query=  294.87ms ×内核88.357  ×端到端1.246   Recall=0.99999 RRF=1.0000 Δscore=5.40e-07
  k=10000 B=8   lance=26073.53ms gemm/query=  279.40ms ×内核93.249  ×端到端1.247   Recall=0.99999 RRF=1.0000 Δscore=5.40e-07

--- 过滤组 mosaic_false | where=is_searchable = true AND has_mosaic = false | 候选 149176/149176 (100.0%) | candidate_ms(scalar)=20739.3 ids_only=20725.7
  k=10    B=1   lance=22770.53ms gemm/query=   57.12ms ×内核395.591 ×端到端1.092   Recall=1.00000 RRF=1.0000 Δscore=8.30e-07
  k=10    B=4   lance=22770.53ms gemm/query=   35.09ms ×内核647.339 ×端到端1.093   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=10    B=8   lance=22770.53ms gemm/query=   21.30ms ×内核1066.096 ×端到端1.094   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=1   lance=22830.21ms gemm/query=   66.37ms ×内核304.874 ×端到端1.1     Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=4   lance=22830.21ms gemm/query=   32.75ms ×内核698.919 ×端到端1.102   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=8   lance=22830.21ms gemm/query=   23.99ms ×内核954.371 ×端到端1.103   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=1000  B=1   lance=23196.88ms gemm/query=   74.39ms ×内核303.579 ×端到端1.115   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=1000  B=4   lance=23196.88ms gemm/query=   54.60ms ×内核425.156 ×端到端1.116   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=1000  B=8   lance=23196.88ms gemm/query=   43.71ms ×内核531.065 ×端到端1.117   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=10000 B=1   lance=25171.63ms gemm/query=  316.10ms ×内核71.177  ×端到端1.212   Recall=1.00000 RRF=1.0000 Δscore=1.01e-06
  k=10000 B=4   lance=25171.63ms gemm/query=  315.30ms ×内核81.12   ×端到端1.215   Recall=1.00000 RRF=1.0000 Δscore=5.40e-07
  k=10000 B=8   lance=25171.63ms gemm/query=  260.42ms ×内核98.213  ×端到端1.218   Recall=1.00000 RRF=1.0000 Δscore=5.40e-07

--- 过滤组 duration_gte | where=is_searchable = true AND duration >= 1.0 | 候选 64547/149176 (43.3%) | candidate_ms(scalar)=20022.0 ids_only=20326.1
  k=10    B=1   lance=22024.71ms gemm/query=   38.49ms ×内核546.049 ×端到端1.104   Recall=1.00000 RRF=1.0000 Δscore=8.30e-07
  k=10    B=4   lance=22024.71ms gemm/query=   32.68ms ×内核677.601 ×端到端1.104   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=10    B=8   lance=22024.71ms gemm/query=   24.22ms ×内核914.195 ×端到端1.105   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=1   lance=22175.22ms gemm/query=   70.37ms ×内核319.688 ×端到端1.106   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=100   B=4   lance=22175.22ms gemm/query=   35.50ms ×内核625.633 ×端到端1.107   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=100   B=8   lance=22175.22ms gemm/query=   25.16ms ×内核883.031 ×端到端1.108   Recall=1.00000 RRF=1.0000 Δscore=3.60e-07
  k=1000  B=1   lance=22513.49ms gemm/query=   78.41ms ×内核292.6   ×端到端1.119   Recall=1.00000 RRF=1.0000 Δscore=8.90e-07
  k=1000  B=4   lance=22513.49ms gemm/query=   54.82ms ×内核410.399 ×端到端1.121   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=1000  B=8   lance=22513.49ms gemm/query=   47.99ms ×内核468.811 ×端到端1.121   Recall=1.00000 RRF=1.0000 Δscore=4.20e-07
  k=10000 B=1   lance=23909.17ms gemm/query=  277.26ms ×内核77.156  ×端到端1.178   Recall=1.00000 RRF=1.0000 Δscore=1.01e-06
  k=10000 B=4   lance=23909.17ms gemm/query=  304.53ms ×内核78.679  ×端到端1.179   Recall=1.00000 RRF=1.0000 Δscore=4.80e-07
  k=10000 B=8   lance=23909.17ms gemm/query=  269.42ms ×内核88.934  ×端到端1.181   Recall=1.00000 RRF=1.0000 Δscore=4.80e-07

--- 过滤组 tags_all | where=is_searchable = true AND array_has_all(tags, ['cat']) | 候选 0/149176 (0.0%) | candidate_ms(scalar)=20468.4 ids_only=21266.3
  k=10    B=1   lance=22867.82ms gemm/query=   36.27ms ×内核590.2   ×端到端1.116   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10    B=4   lance=22867.82ms gemm/query=   30.95ms ×内核739.65  ×端到端1.117   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10    B=8   lance=22867.82ms gemm/query=   22.05ms ×内核1038.253 ×端到端1.117   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=100   B=1   lance=23040.97ms gemm/query=   63.20ms ×内核420.543 ×端到端1.198   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=100   B=4   lance=23040.97ms gemm/query=   31.41ms ×内核782.66  ×端到端1.199   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=100   B=8   lance=23040.97ms gemm/query=   23.38ms ×内核1051.54 ×端到端1.2     Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=1000  B=1   lance=22923.16ms gemm/query=   56.12ms ×内核396.765 ×端到端1.115   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=1000  B=4   lance=22923.16ms gemm/query=   32.87ms ×内核696.115 ×端到端1.116   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=1000  B=8   lance=22923.16ms gemm/query=   21.73ms ×内核1052.768 ×端到端1.117   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10000 B=1   lance=23055.02ms gemm/query=   48.82ms ×内核466.222 ×端到端1.171   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10000 B=4   lance=23055.02ms gemm/query=   31.04ms ×内核773.955 ×端到端1.172   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10000 B=8   lance=23055.02ms gemm/query=   20.05ms ×内核1197.961 ×端到端1.172   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]

--- 过滤组 tags_any | where=is_searchable = true AND array_has_any(tags, ['cat', 'dog']) | 候选 0/149176 (0.0%) | candidate_ms(scalar)=19835.1 ids_only=20561.4
  k=10    B=1   lance=22845.59ms gemm/query=   58.49ms ×内核412.421 ×端到端1.148   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10    B=4   lance=22845.59ms gemm/query=   33.42ms ×内核683.461 ×端到端1.15    Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10    B=8   lance=22845.59ms gemm/query=   20.24ms ×内核1128.669 ×端到端1.15    Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=100   B=1   lance=22844.63ms gemm/query=   36.93ms ×内核594.073 ×端到端1.152   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=100   B=4   lance=22844.63ms gemm/query=   33.00ms ×内核693.79  ×端到端1.152   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=100   B=8   lance=22844.63ms gemm/query=   21.27ms ×内核1076.051 ×端到端1.153   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=1000  B=1   lance=22755.12ms gemm/query=   44.68ms ×内核490.184 ×端到端1.144   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=1000  B=4   lance=22755.12ms gemm/query=   29.87ms ×内核761.365 ×端到端1.145   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=1000  B=8   lance=22755.12ms gemm/query=   20.39ms ×内核1115.377 ×端到端1.145   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10000 B=1   lance=23018.11ms gemm/query=   36.43ms ×内核621.866 ×端到端1.16    Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10000 B=4   lance=23018.11ms gemm/query=   32.09ms ×内核718.234 ×端到端1.16    Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]
  k=10000 B=8   lance=23018.11ms gemm/query=   21.27ms ×内核1083.286 ×端到端1.161   Recall=1.00000 RRF=1.0000 Δscore=0.00e+00  [k≥候选数,退化]

==============================================================================
✓ 结果已写入 H:\project\media-search\stage0_full.json
说明：Lance 原路径为 Ground Truth；CPU GEMM 为阶段 1 后端的等价性对照。
口径：speedup_total 为内核对比（不含候选获取）；
      candidate_ms 采用列裁剪后的 scalar_ms（真实 ScalarColumnCache 成本），
      不再是 to_list() 全列物化；--measure-full 可额外测旧口径对照。
      speedup_end_to_end_conservative 已在 GEMM 侧补上 candidate_ms×查询数。
      degenerate_k_ge_candidates=true 时 Recall=1 属退化结果，无正确性含义。
GPU / Hybrid 结论需在阶段 2/3 用同一套指标补齐，不得跨机外推。
