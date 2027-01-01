python scripts\compact_lancedb.py --step inspect
== 只读体检（未写数据库）==
  data_dir     : H:\project\media-search\data-a
  lancedb 目录 : H:\project\media-search\data-a\lancedb  占用 254.67 GB
  磁盘         : 空闲 64.5 GB (6.45%)
  media : rows=149176 version=223726 versions=223726 fragments=64637 data_files=64637 deletion_files=2
          API: cleanup_old_versions=True compact_files=True optimize=True
  face  : rows=83221 version=35499 versions=35499 fragments=1 data_files=1 deletion_files=0
          API: cleanup_old_versions=True compact_files=True optimize=True
  本地原文件缺失的数据默认保留（不 stat 用于删除、不删任何行/文件；加 --check-files 可只读统计）

报告: data-a\compact_reports\inspect.json
提示：下一步运行 --step fingerprint 生成校验指纹；执行写操作前必须停服并显式确认。


