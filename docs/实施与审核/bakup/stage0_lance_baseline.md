
(animatediff) H:\project\media-search>python tools/verification/stage0_lance_baseline.py --out stage0_baseline.json
==============================================================================
PolySeek 阶段 0 基准：真实 Lance 原路径 vs CPU 批量 GEMM
==============================================================================
快照: N=149176 D=768 | 458.27 MB / 437.04 MiB | table_version=223726
环境: Python 3.10.22 | numpy 1.26.4 | Windows AMD64

--- 过滤组 none | where=is_searchable = true | 候选 149176/149176 (100.0%) | candidate_ms=21131.7
  k=100   B=1   lance= 8697.48ms gemm/query=   13.12ms ×918.625 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.22e-04
  k=100   B=8   lance= 8697.48ms gemm/query=    5.22ms ×2339.585 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.23e-04

--- 过滤组 media_image | where=is_searchable = true AND media_type = 'image' | 候选 84629/149176 (56.7%) | candidate_ms=13598.0
  k=100   B=1   lance= 8777.68ms gemm/query=   14.95ms ×701.654 (总耗时) Recall=0.99125 RRF=1.0000 Δscore=4.22e-04
  k=100   B=8   lance= 8777.68ms gemm/query=    5.42ms ×1968.588 (总耗时) Recall=0.99125 RRF=1.0000 Δscore=4.23e-04

--- 过滤组 mosaic_false | where=is_searchable = true AND has_mosaic = false | 候选 149176/149176 (100.0%) | candidate_ms=14930.0
  k=100   B=1   lance= 6839.00ms gemm/query=   12.03ms ×561.404 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.22e-04
  k=100   B=8   lance= 6839.00ms gemm/query=    5.28ms ×1294.886 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.23e-04

==============================================================================
✓ 结果已写入 H:\project\media-search\stage0_baseline.json
说明：Lance 原路径为 Ground Truth；CPU GEMM 为阶段 1 后端的等价性对照。
GPU / Hybrid 结论需在阶段 2/3 用同一套指标补齐，不得跨机外推。

(animatediff) H:\project\media-search>python tools/verification/stage0_lance_baseline.py --out stage0_full.json --full
==============================================================================
PolySeek 阶段 0 基准：真实 Lance 原路径 vs CPU 批量 GEMM
==============================================================================
快照: N=149176 D=768 | 458.27 MB / 437.04 MiB | table_version=223726
环境: Python 3.10.22 | numpy 1.26.4 | Windows AMD64

--- 过滤组 none | where=is_searchable = true | 候选 149176/149176 (100.0%) | candidate_ms=12901.0
  k=10    B=1   lance= 6785.52ms gemm/query=   11.59ms ×575.998 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=10    B=4   lance= 6785.52ms gemm/query=    6.88ms ×990.989 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=10    B=8   lance= 6785.52ms gemm/query=    4.35ms ×1568.159 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=100   B=1   lance= 8872.47ms gemm/query=   13.35ms ×618.893 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.22e-04
  k=100   B=4   lance= 8872.47ms gemm/query=    8.26ms ×992.869 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.23e-04
  k=100   B=8   lance= 8872.47ms gemm/query=    5.07ms ×1615.593 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.23e-04
  k=1000  B=1   lance= 6887.76ms gemm/query=   17.35ms ×301.196 (总耗时) Recall=0.99838 RRF=1.0000 Δscore=4.49e-04
  k=1000  B=4   lance= 6887.76ms gemm/query=   12.19ms ×585.227 (总耗时) Recall=0.99838 RRF=1.0000 Δscore=4.49e-04
  k=1000  B=8   lance= 6887.76ms gemm/query=    9.93ms ×718.347 (总耗时) Recall=0.99838 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=1   lance=13991.44ms gemm/query=  286.17ms ×46.555 (总耗时) Recall=0.99891 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=4   lance=13991.44ms gemm/query=  294.72ms ×51.758 (总耗时) Recall=0.99891 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=8   lance=13991.44ms gemm/query=  273.67ms ×55.739 (总耗时) Recall=0.99891 RRF=1.0000 Δscore=4.49e-04

--- 过滤组 media_image | where=is_searchable = true AND media_type = 'image' | 候选 84629/149176 (56.7%) | candidate_ms=35703.0
  k=10    B=1   lance= 7009.34ms gemm/query=   38.90ms ×281.407 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=10    B=4   lance= 7009.34ms gemm/query=   30.37ms ×406.219 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=10    B=8   lance= 7009.34ms gemm/query=   24.02ms ×513.734 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=100   B=1   lance=22977.08ms gemm/query=   52.04ms ×364.172 (总耗时) Recall=0.99125 RRF=1.0000 Δscore=4.22e-04
  k=100   B=4   lance=22977.08ms gemm/query=   33.67ms ×563.847 (总耗时) Recall=0.99125 RRF=1.0000 Δscore=4.23e-04
  k=100   B=8   lance=22977.08ms gemm/query=   27.69ms ×685.43 (总耗时) Recall=0.99125 RRF=1.0000 Δscore=4.23e-04
  k=1000  B=1   lance= 6999.39ms gemm/query=   17.15ms ×700.717 (总耗时) Recall=0.99825 RRF=1.0000 Δscore=4.49e-04
  k=1000  B=4   lance= 6999.39ms gemm/query=   18.60ms ×650.944 (总耗时) Recall=0.99825 RRF=1.0000 Δscore=4.49e-04
  k=1000  B=8   lance= 6999.39ms gemm/query=   10.08ms ×1201.106 (总耗时) Recall=0.99825 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=1   lance=15005.13ms gemm/query=  313.19ms ×47.486 (总耗时) Recall=0.99874 RRF=0.9990 Δscore=4.49e-04
  k=10000 B=4   lance=15005.13ms gemm/query=  313.99ms ×50.56  (总耗时) Recall=0.99874 RRF=0.9990 Δscore=4.49e-04
  k=10000 B=8   lance=15005.13ms gemm/query=  301.17ms ×52.712 (总耗时) Recall=0.99874 RRF=0.9990 Δscore=4.49e-04

--- 过滤组 mosaic_false | where=is_searchable = true AND has_mosaic = false | 候选 149176/149176 (100.0%) | candidate_ms=45749.2
  k=10    B=1   lance=21954.08ms gemm/query=   12.51ms ×1404.058 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=10    B=4   lance=21954.08ms gemm/query=    7.62ms ×2493.988 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=10    B=8   lance=21954.08ms gemm/query=    4.58ms ×4151.758 (总耗时) Recall=1.00000 RRF=1.0000 Δscore=4.09e-04
  k=100   B=1   lance=21857.76ms gemm/query=   13.13ms ×1531.761 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.22e-04
  k=100   B=4   lance=21857.76ms gemm/query=    7.77ms ×2560.431 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.23e-04
  k=100   B=8   lance=21857.76ms gemm/query=    5.48ms ×3630.877 (总耗时) Recall=0.99375 RRF=1.0000 Δscore=4.23e-04
  k=1000  B=1   lance= 6916.67ms gemm/query=   22.79ms ×379.326 (总耗时) Recall=0.99838 RRF=1.0000 Δscore=4.49e-04
  k=1000  B=4   lance= 6916.67ms gemm/query=   12.58ms ×662.986 (总耗时) Recall=0.99838 RRF=1.0000 Δscore=4.49e-04
  k=1000  B=8   lance= 6916.67ms gemm/query=   10.50ms ×794.888 (总耗时) Recall=0.99838 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=1   lance= 9745.34ms gemm/query=  126.72ms ×81.737 (总耗时) Recall=0.99891 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=4   lance= 9745.34ms gemm/query=   79.35ms ×123.39 (总耗时) Recall=0.99891 RRF=1.0000 Δscore=4.49e-04
  k=10000 B=8   lance= 9745.34ms gemm/query=   75.97ms ×128.868 (总耗时) Recall=0.99891 RRF=1.0000 Δscore=4.49e-04

--- 过滤组 duration_gte | where=is_searchable = true AND duration >= 1.0 | 候选 64547/149176 (43.3%) | candidate_ms=10707.3
  k=10    B=1   lance=22459.62ms gemm/query=   38.08ms ×439.689 (总耗时) Recall=0.98750 RRF=1.0000 Δscore=2.86e-04
  k=10    B=4   lance=22459.62ms gemm/query=   33.20ms ×562.297 (总耗时) Recall=0.98750 RRF=1.0000 Δscore=2.86e-04
  k=10    B=8   lance=22459.62ms gemm/query=   21.46ms ×869.809 (总耗时) Recall=0.98750 RRF=1.0000 Δscore=2.86e-04
  k=100   B=1   lance= 7876.38ms gemm/query=   12.56ms ×722.048 (总耗时) Recall=0.99500 RRF=1.0000 Δscore=3.47e-04
  k=100   B=4   lance= 7876.38ms gemm/query=    8.32ms ×1089.405 (总耗时) Recall=0.99500 RRF=1.0000 Δscore=3.47e-04
  k=100   B=8   lance= 7876.38ms gemm/query=    5.66ms ×1602.985 (总耗时) Recall=0.99500 RRF=1.0000 Δscore=3.47e-04
  k=1000  B=1   lance=13800.14ms gemm/query=   92.60ms ×163.68 (总耗时) Recall=0.99913 RRF=1.0000 Δscore=3.58e-04
  k=1000  B=4   lance=13800.14ms gemm/query=   54.56ms ×266.124 (总耗时) Recall=0.99913 RRF=1.0000 Δscore=3.58e-04
  k=1000  B=8   lance=13800.14ms gemm/query=   47.42ms ×306.175 (总耗时) Recall=0.99913 RRF=1.0000 Δscore=3.58e-04
  k=10000 B=1   lance=23958.16ms gemm/query=  290.31ms ×73.645 (总耗时) Recall=0.99994 RRF=1.0000 Δscore=3.71e-04
  k=10000 B=4   lance=23958.16ms gemm/query=  288.06ms ×83.592 (总耗时) Recall=0.99994 RRF=1.0000 Δscore=3.72e-04
  k=10000 B=8   lance=23958.16ms gemm/query=  280.08ms ×85.973 (总耗时) Recall=0.99994 RRF=1.0000 Δscore=3.72e-04

--- 过滤组 tags_all | where=is_searchable = true AND array_has_all(tags, ['cat']) | 候选 0/149176 (0.0%) | candidate_ms=25986.3
  k=10    B=1   lance=23439.40ms gemm/query=   59.44ms ×420.797 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10    B=4   lance=23439.40ms gemm/query=   30.25ms ×787.358 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10    B=8   lance=23439.40ms gemm/query=   21.78ms ×1093.443 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=100   B=1   lance=23306.80ms gemm/query=   52.30ms ×452.905 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=100   B=4   lance=23306.80ms gemm/query=   29.20ms ×779.596 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=100   B=8   lance=23306.80ms gemm/query=   18.61ms ×1223.055 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=1000  B=1   lance=23222.37ms gemm/query=   56.39ms ×451.823 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=1000  B=4   lance=23222.37ms gemm/query=   32.34ms ×753.513 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=1000  B=8   lance=23222.37ms gemm/query=   22.86ms ×1066.176 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10000 B=1   lance=22662.27ms gemm/query=   12.18ms ×1661.482 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10000 B=4   lance=22662.27ms gemm/query=    7.02ms ×2898.961 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10000 B=8   lance=22662.27ms gemm/query=    4.27ms ×4764.688 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00

--- 过滤组 tags_any | where=is_searchable = true AND array_has_any(tags, ['cat', 'dog']) | 候选 0/149176 (0.0%) | candidate_ms=14545.6
  k=10    B=1   lance= 7801.73ms gemm/query=   11.09ms ×1768.592 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10    B=4   lance= 7801.73ms gemm/query=    6.67ms ×2920.539 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10    B=8   lance= 7801.73ms gemm/query=    4.01ms ×4850.977 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=100   B=1   lance= 6863.77ms gemm/query=   44.03ms ×196.663 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=100   B=4   lance= 6863.77ms gemm/query=   27.04ms ×329.063 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=100   B=8   lance= 6863.77ms gemm/query=   17.66ms ×503.838 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=1000  B=1   lance=18200.62ms gemm/query=   11.06ms ×1429.921 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=1000  B=4   lance=18200.62ms gemm/query=    7.10ms ×2232.354 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=1000  B=8   lance=18200.62ms gemm/query=    4.31ms ×3679.278 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10000 B=1   lance=16085.30ms gemm/query=   11.85ms ×1265.043 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10000 B=4   lance=16085.30ms gemm/query=    7.96ms ×1860.813 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00
  k=10000 B=8   lance=16085.30ms gemm/query=    4.44ms ×3336.682 (总耗时) Recall=0.00000 RRF=0.0000 Δscore=0.00e+00

==============================================================================
✓ 结果已写入 H:\project\media-search\stage0_full.json
说明：Lance 原路径为 Ground Truth；CPU GEMM 为阶段 1 后端的等价性对照。
GPU / Hybrid 结论需在阶段 2/3 用同一套指标补齐，不得跨机外推。
