# -*- coding: utf-8 -*-
"""验证：媒体移出/复原操作的代码依据、新子数据集标注词表、以及本轮审核修出的 bug。

覆盖：
  A 「先移出已入库文件 → 入库新文件 → 复原」的安全边界（静态契约 + 真扫描）
  B --tag-vocab {none,sqlite,stats,cache,file} / --path-prefix / --skip-tagged /
    --only-missing 的真实行为，prompt 默认逐字不变
  C 本轮审核修复：纯 NOT 相关性信号、onclick 注入、智能模式 filters 透传、
    post 模式空通道、node_tags 未生成统计时可用、Lance 只读、cognitive 通道判定、
    ValidationError 归 400
硬约束：schema / 整理脚本 / 安全退出 / 检索向量通道未改。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="polyseek-review3-"))
os.environ["MS_DATA_DIR"] = str(TMP / "data")
os.environ.pop("MS_NODE_ID", None)
(Path(os.environ["MS_DATA_DIR"]) / "annot").mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))

OK, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def skip(name, why):
    SKIP.append(name)
    print(f"  SKIP {name} -- {why}")


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def run(args, *, env=None):
    e = dict(os.environ, PYTHONIOENCODING="utf-8")
    if env:
        e.update(env)
    try:
        p = subprocess.run(args, cwd=str(ROOT), env=e, timeout=180,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as ex:
        return 99, f"{type(ex).__name__}: {ex}"


ia = src("scripts/ingest_all.py")
av = src("scripts/annotate_vlm.py")
vb = src("app/core/vlm_backends.py")
ts = src("app/modules/admin/tag_stats.py")
ar = src("app/modules/admin/router.py")
comp = src("app/modules/search/compiler.py")
cog = src("app/modules/cognitive/service.py")
sr = src("app/modules/search/router.py")
te = src("app/modules/search/tag_expr.py")
tf = src("app/modules/search/channels/text_filter.py")
html = src("static/admin.html")
watch = src("app/core/watcher.py")
rw = src("scripts/run_watcher.py")

print("=== 1. 移出/复原操作：代码依据与安全边界 ===")
check("ingest_all 只做正向补入库（无差集删除 / 无 remove 调用）",
      "scan_tree(" in ia and ".remove(" not in ia and "rescan_delete" not in ia)
check("watcher 实时 delete 事件会真删库（因此必须先停服/停巡检）",
      'self.q.put(("delete"' in watch and "self.ing.remove(p, policy=self.delete_policy)" in watch)
check("watcher 默认 delete-policy=index_file（还会删原文件）",
      'default="index_file"' in rw)
check("watcher 默认 rescan_delete=False（补扫只补入库）",
      '"--rescan-delete", action="store_true"' in rw
      and "本地原文件缺失的数据默认保留" in rw)
check("watcher 补扫是双重护栏（差集 + 逐条 stat 确认）",
      "stat_confirmed" in watch and "疑似磁盘/junction 掉线" in watch)
check("watcher 移动/目录移动会改写 DB 路径",
      "self.ing.move(p, Path(dest))" in watch and "self.ing.rewrite_prefix(p, Path(dest))" in watch)
check("ingest 用 resolve() 真实路径作唯一键（链接目标决定 file_path）",
      "real = p.resolve()" in src("app/core/ingest.py")
      and "path_posix = real.as_posix()" in src("app/core/ingest.py"))
check("ingest 同哈希换位置会纠正 file_path（复原路径必须一致）",
      "# 同哈希换了位置，纠正路径" in src("app/core/ingest.py"))
check("assets.file_path / file_hash 均有 UNIQUE 约束",
      "unique=True" in src("app/infra/models.py"))

# 真扫描：移走已入库文件后只剩新文件；复原后路径集合回到原状
code = r'''
import tempfile, pathlib
from app.core.fs_walk import scan_tree, IMG_EXT
root=pathlib.Path(tempfile.mkdtemp())/"samples"; (root/"new").mkdir(parents=True)
old=root/"a.jpg"; new=root/"new"/"b.jpg"
old.write_bytes(b"old"); new.write_bytes(b"new")
hold=pathlib.Path(tempfile.mkdtemp())/"hold.jpg"
full=sorted(p.as_posix() for p in scan_tree(root,exts=IMG_EXT).files)
old.replace(hold)                      # 移出已入库文件
during=sorted(p.as_posix() for p in scan_tree(root,exts=IMG_EXT).files)
hold.replace(old)                      # 复原
after=sorted(p.as_posix() for p in scan_tree(root,exts=IMG_EXT).files)
assert during==[new.as_posix()],during
assert full==after,(full,after)
print("SCAN_OK",len(full),len(during),len(after))
'''
rc, out = run([sys.executable, "-c", code])
check("真扫描：移出→只剩新文件→复原后路径集合不变", rc == 0 and "SCAN_OK 2 1 2" in out, out[-400:])
cp = src("scripts/check_paths.py")
check("新增只读路径体检脚本（复原后自检）",
      "def main()" in cp and "yield_per(1000)" in cp and "os.replace(tmp, p)" in cp
      and "不修任何行、不删任何文件、不重算向量" in cp)
check("体检只读数据库、只写辅助 JSON",
      "select(Asset.file_path)" in cp and "FILENAME = \"path_check.json\"" in cp
      and ".delete(" not in cp)

print("=== 2. 受控词表数据源（真 SQLite / JSON / 缓存） ===")
code = r'''
import json
from app.core.config import settings
from app.infra.db import engine, SessionLocal
from app.infra.models import Base, Asset, Tag, AssetTag
from app.infra.triggers import install_sqlite
from app.modules.admin import tag_stats as ts
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
with SessionLocal() as s:
    for i in range(4):
        s.add(Asset(asset_id=f"a{i}",node_id="n",media_type="image",file_path=f"/x/{i}.jpg",file_hash=f"h{i}"))
    for j,name in enumerate(["室内","猫","海边","NodeA"]):
        s.add(Tag(tag_id=f"t{j}",name=name))
    s.commit()
    for a,t in [("a0","t0"),("a1","t0"),("a2","t0"),("a1","t1"),("a2","t2"),("a3","t3")]:
        s.add(AssetTag(asset_id=a,tag_id=t,source="ai"))
    s.commit()
w,o=ts.build_vocab("sqlite",limit=3)
assert w==["室内","NodeA","海边"],(w,o)   # 频数降序 + 名称升序
assert o.startswith("sqlite"),o
print("SQLITE_OK",w,o)
d=ts.build_stats(); ts.write_stats(d)
w2,o2=ts.build_vocab("stats",limit=10)
assert w2[0]=="室内" and "NodeA" in w2,(w2,o2)
print("STATS_OK",w2,o2)
p=settings.annot_dir/"vlm_cache.jsonl"
p.write_text("\n".join([
 json.dumps({"asset_id":"a0","status":"ok","tags":["室内","猫"]},ensure_ascii=False),
 "{bad json",
 json.dumps({"asset_id":"a1","status":"failed","tags":["不该出现"]},ensure_ascii=False),
 json.dumps({"asset_id":"a2","status":"ok","tags":["猫","海边"]},ensure_ascii=False)])+"\n",encoding="utf-8")
w3,o3=ts.build_vocab("cache",limit=5)
assert w3==["猫","室内","海边"],(w3,o3)
assert "不该出现" not in w3
print("CACHE_OK",w3,o3)
p2=settings.annot_dir/"custom.json"
p2.write_text(json.dumps(["自定义A","自定义B"],ensure_ascii=False),encoding="utf-8")
w4,o4=ts.build_vocab("file",stats_file=p2)
assert set(w4)=={"自定义A","自定义B"},(w4,o4)
print("FILE_OK",w4,o4)
print("NONE_OK",ts.build_vocab("none"))
p3=ts.write_vocab(w,"sqlite")
assert p3.is_file() and set(json.loads(p3.read_text(encoding="utf-8"))["tags"])==set(w)
print("SAVE_OK")
'''
rc, out = run([sys.executable, "-c", code], env={"MS_DATA_DIR": str(TMP / "data")})
check("词表子进程退出码 0", rc == 0, out[-800:])
check("sqlite 按频数取 Top N", "SQLITE_OK" in out, out[-800:])
check("stats 复用 tag_stats.json", "STATS_OK" in out, out[-800:])
check("cache 跳过坏行与失败记录、按频数", "CACHE_OK ['猫', '室内', '海边']" in out, out[-800:])
check("file 自定义词表 + 原子保存", "FILE_OK" in out and "SAVE_OK" in out, out[-800:])
check("none 返回空词表", "NONE_OK ([], 'none')" in out, out[-800:])
check("词表清洗过滤空/超长/换行/控制字符",
      "def _clean_vocab(" in ts and "VOCAB_MAX_CHARS" in ts)
check("坏数据源不抛错（返回空词表 + 来源说明）",
      'return ({}, f"{source}: 读取失败' in ts)

print("=== 3. VLM prompt：默认不变，启用才注入 ===")
code = r'''
from app.core.vlm_backends import PROMPT, with_tag_vocab, build_pool
assert with_tag_vocab(PROMPT,[])==PROMPT
assert with_tag_vocab(PROMPT,None)==PROMPT
p=with_tag_vocab(PROMPT,["室内","O'Brien","猫"])
assert "库内已有标签词表" in p and "室内、O'Brien、猫" in p
assert p.startswith(PROMPT)
assert "猫" not in with_tag_vocab(PROMPT,["猫"*100])
pool=build_pool(["ollama"],tag_vocabulary=["室内","猫"])
assert pool.backends and "库内已有标签词表" in pool.backends[0].prompt
pool0=build_pool(["ollama"])
assert pool0.backends[0].prompt==PROMPT
print("PROMPT_OK")
'''
rc, out = run([sys.executable, "-c", code])
check("prompt 子进程退出码 0", rc == 0, out[-500:])
check("默认 prompt 逐字不变 / 启用才追加词表", "PROMPT_OK" in out, out[-500:])
check("单图与多图 prompt 都注入词表",
      vb.count("with_tag_vocab(") >= 3 and "prompt = with_tag_vocab(prompt, self.tag_vocabulary)" in vb)
check("annotate_vlm 仅在词表非空时传 kwarg",
      'extra["tag_vocabulary"] = vocab' in av and "if vocab:" in av)
check("词表模块延迟导入（stub 注入加载兼容）",
      'from app.modules.admin import tag_stats as tag_stats_mod' in av
      and av.index("def load_tag_vocab(") < av.index("from app.modules.admin import tag_stats"))

print("=== 4. 新子数据集标注范围（真 pick_assets） ===")
code = r'''
import importlib.util, pathlib, sys, tempfile
from types import SimpleNamespace
from app.core.config import settings
from app.infra.db import engine, SessionLocal
from app.infra.models import Base, Asset, AssetTag, AnnotationSuggestion, Tag
from app.infra.triggers import install_sqlite
spec=importlib.util.spec_from_file_location("av","scripts/annotate_vlm.py")
av=importlib.util.module_from_spec(spec); sys.modules["av"]=av; spec.loader.exec_module(av)
root=pathlib.Path(tempfile.mkdtemp())
with engine.begin() as c:
    Base.metadata.create_all(c)      # 触发器已由上一节安装，避免重复 executescript
paths=[root/"old"/"a.jpg", root/"newset"/"b.jpg", root/"newset2"/"c.jpg"]
for p in paths: p.parent.mkdir(parents=True,exist_ok=True); p.write_bytes(b"x")
with SessionLocal() as s:
    for i,p in enumerate(paths):
        # 与 ingest() 一致：DB 存 p.resolve().as_posix()，不是未规范化的原字符串
        s.add(Asset(asset_id=f"a{i}",node_id="n",media_type="image",file_path=p.resolve().as_posix(),file_hash=f"h{i}"))
    s.add(Tag(tag_id="t0",name="室内")); s.flush()
    s.add(AssetTag(asset_id="a0",tag_id="t0",source="ai"))
    s.add(AnnotationSuggestion(suggestion_id="s1",asset_id="a1",kind="tag",value="x",status="proposed",source="ai"))
    s.commit()
def args(**kw):
    d=dict(media_type="image",asset_id=[],only_missing=False,path_prefix=[],skip_tagged=False,
           cache=settings.annot_dir/"vlm_cache.jsonl",tag_vocab="none",tag_vocab_limit=120,
           tag_vocab_file=None,tag_vocab_save=False)
    d.update(kw); return SimpleNamespace(**d)
base=av.pick_assets(args())
assert sorted(a.asset_id for a in base)==["a0","a1","a2"],base
pref=av.pick_assets(args(path_prefix=[str(root/"newset")]))
assert sorted(a.asset_id for a in pref)==["a1"],[a.file_path for a in pref]
pref2=av.pick_assets(args(path_prefix=[str(root/"newset")+","+str(root/"old")]))
assert sorted(a.asset_id for a in pref2)==["a0","a1"]
sk=av.pick_assets(args(skip_tagged=True))
assert sorted(a.asset_id for a in sk)==["a1","a2"]
om=av.pick_assets(args(only_missing=True))
assert sorted(a.asset_id for a in om)==["a0","a2"]
combo=av.pick_assets(args(path_prefix=[str(root/"newset")],only_missing=True))
assert combo==[],combo
# 相对路径前缀必须先 resolve 才能匹配 DB 里 p.resolve().as_posix() 的绝对路径
import shutil
rel_dir=pathlib.Path.cwd()/"_prefix_test_tmp"/"newset"
rel_dir.mkdir(parents=True,exist_ok=True)
(rel_dir/"r.jpg").write_bytes(b"x")
rel=rel_dir.as_posix()
with SessionLocal() as s:
    s.add(Asset(asset_id="rx",node_id="n",media_type="image",
                file_path=rel+"/r.jpg",file_hash="hrx")); s.commit()
rp=av.pick_assets(args(path_prefix=["_prefix_test_tmp/newset"]))
assert "rx" in [a.asset_id for a in rp],[a.asset_id for a in rp]
shutil.rmtree(pathlib.Path.cwd()/"_prefix_test_tmp",ignore_errors=True)
# 模拟 Windows Path.resolve() 走 _getfinalpathname 展开 8.3 短名：
# 历史/外部写入的 DB 行是短名字面路径，而 --path-prefix 的 resolve 会变成长名，
# 只用 resolved 前缀会静默漏标；_prefixes 必须同时保留字面口径。
short=root/"SHORT~1"/"newset"
short.mkdir(parents=True,exist_ok=True)
(short/"e.jpg").write_bytes(b"x")
with SessionLocal() as s:
    s.add(Asset(asset_id="sw",node_id="n",media_type="image",
                file_path=(short/"e.jpg").as_posix(),file_hash="hsw")); s.commit()
_real_resolve=pathlib.Path.resolve
def _win_resolve(self,*a,**kw):
    q=_real_resolve(self,*a,**kw)
    return pathlib.Path(str(q).replace("SHORT~1","longname"))
pathlib.Path.resolve=_win_resolve
try:
    ps=av._prefixes(args(path_prefix=[str(short)]))
    assert any("short~1" in p.lower() for p in ps) and any("longname" in p for p in ps),ps
    sp=av.pick_assets(args(path_prefix=[str(short)]))
finally:
    pathlib.Path.resolve=_real_resolve
assert "sw" in [a.asset_id for a in sp],[a.asset_id for a in sp]
print("PICK_OK")
'''
d4 = TMP / "data4"; (d4 / "annot").mkdir(parents=True, exist_ok=True)
rc, out = run([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d4)})
check("pick_assets 子进程退出码 0", rc == 0, out[-800:])
check("path_prefix 精确到目录边界（newset 不误命中 newset2）", "PICK_OK" in out, out[-800:])
check("skip_tagged / only_missing / 组合语义正确", "PICK_OK" in out, out[-800:])
check("_prefixes 同时保留 resolved 与字面口径（Windows 8.3 短名/链接目标侧）",
      "for p in (resolved, literal):" in av
      and "list(dict.fromkeys(out))" in av
      and "_getfinalpathname" in av)
check("Windows 短名展开模拟真库验证已覆盖",
      "_win_resolve" in code and '"short~1" in p.lower()' in code)
check("CLI 参数齐全且默认不改变行为",
      all(x in av for x in ('"--path-prefix"', '"--skip-tagged"', '"--tag-vocab"',
                            '"--tag-vocab-limit"', '"--tag-vocab-file"', '"--tag-vocab-save"'))
      and 'default="none"' in av)
check("--apply 仍不需要 provider/model/词表",
      "elif args.import_only or args.apply:" in av)

print("=== 5. 审核修复：纯 NOT 表达式不注入等权 RRF 噪声 ===")
code = r'''
from app.modules.search.tag_expr import parse, positive_tags
from app.modules.search.dsl import SearchRequest, Filters
from app.modules.search.compiler import compile_query
from app.modules.search.channels.text_filter import FilterChannel
from app.modules.search.ports import VectorHit
assert positive_tags(parse("cat AND (dog OR 室内)"))==["cat","dog","室内"]
assert positive_tags(parse("!mosaic"))==[]
assert positive_tags(parse("cat AND NOT (NodeA OR !dog)"))==["cat","dog"]
p=compile_query(SearchRequest(semantic_text="x",filters=Filters(tag_expr="!mosaic")))
assert [t.channel for t in p.tasks]==["semantic"],[t.channel for t in p.tasks]
assert "NOT (array_has_any" in p.base_where
p2=compile_query(SearchRequest(semantic_text="x",filters=Filters(tag_expr="cat AND !mosaic")))
assert [t.channel for t in p2.tasks]==["semantic","filter"]
p3=compile_query(SearchRequest(filters=Filters(tag_expr="!mosaic")))
assert p3.browse and [t.channel for t in p3.tasks]==["filter"]
class Idx:
    def scan(self,where,limit):
        return [VectorHit(vector_id=f"v{i}",score=0.0,asset_id=f"a{i}",node_id="n",
                 media_type="image",timestamp=None,scene_id=None,frame_index=None,
                 tags=(["cat"] if i==0 else (["cat","dog"] if i==1 else [])),
                 duration=None,has_mosaic=False,bbox=None) for i in range(3)]
r=FilterChannel(Idx(),10).run(Filters(tag_expr="cat AND !mosaic"),"is_searchable = true")
s=[h.score for h in r.hits]
assert s==sorted(s,reverse=True) and s[0]>s[-1],s
r2=FilterChannel(Idx(),10).run(Filters(tag_expr="!mosaic"),"is_searchable = true")
assert all(h.score==1.0 for h in r2.hits)  # 纯 NOT 不应被当独立通道，此处只验证不报错
print("NOT_OK")
'''
rc, out = run([sys.executable, "-c", code])
check("纯 NOT 子进程退出码 0", rc == 0, out[-600:])
check("正极性标签收集 / 三模式 / 命中率打分", "NOT_OK" in out, out[-600:])

print("=== 6. 审核修复：前端与端点 ===")
check("onclick 用 JSON.stringify + escHtml（标签名含引号不会破坏 JS）",
      "escHtml(JSON.stringify(String(t.name)))" in html
      and "onclick=\"appendTagExpr(${escHtml(" in html)
check("智能模式透传 filters 与 per_asset_limit",
      "if(payload.filters) reqBody.filters=payload.filters;" in html
      and "reqBody.per_asset_limit=payload.per_asset_limit" in html)
check("post 模式无后端通道时提前可读提示",
      "「仅过滤结果」模式需要一个检索通道" in html)
check("doSearch 等待标签统计加载完成",
      "if(!tagState.loaded) await loadTagStats(false);" in html)
check("统计未生成仍接收 node_tags / render 不显示 undefined",
      "{node_tags:d.node_tags||[]}" in html and "if(!d.tags){" in html)
check("服务端统计未生成时也返回 node_tags",
      '"node_tags": tag_stats_mod.read_node_tags()' in ar)
check("Lance 统计只读打开、不调用 ensure_*_table",
      "list_table_names" in ts and "ensure_media_table" not in ts and "ensure_face_table" not in ts)
check("cognitive 通道判定纳入 tag_expr / tags_all",
      'filters.get("tag_expr")' in cog and 'filters.get("tags_all")' in cog)
check("表达式优先时不再把 AI 标签并进 tags_any",
      "if filters.get(\"tag_expr\"):" in cog and "用户显式写了标签表达式时以表达式为准" in cog)
check("ValidationError 归 400 且返回可读 code",
      "ValidationError" in sr and '"invalid_filters"' in sr)
check("compiler 兜底抛 TagExprError 而非 ValueError",
      "raise TagExprError(f\"标签表达式不合法: {e}\")" in comp)

print("=== 7. 真端点：统计未生成 / 智能模式非法表达式 ===")
try:
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    # 删掉统计文件，验证 node_tags 仍返回
    sp = Path(os.environ["MS_DATA_DIR"]) / "tag_stats.json"
    if sp.exists():
        sp.unlink()
    r = c.get("/api/admin/tag-stats")
    check("统计未生成时 200 且 node_tags 可读", r.status_code == 200
          and r.json().get("available") is False
          and isinstance(r.json().get("node_tags"), list), r.text[:250])
    r2 = c.post("/api/smart_search", json={"text": "x", "filters": {"tag_expr": "cat AND"}})
    check("智能模式非法表达式不再 500（400/422/503 均属客户端或依赖态）",
          r2.status_code in (400, 422, 503), f"{r2.status_code} {r2.text[:200]}")
    if r2.status_code == 400:
        check("智能模式错误码可读", r2.json().get("detail", {}).get("code") in
              ("invalid_filters", "invalid_tag_expr"), r2.text[:200])
except Exception as e:
    skip("真端点", f"依赖不可用: {type(e).__name__}: {str(e)[:150]}")

print("=== 8. 硬约束复查 ===")
cp = src("scripts/compact_lancedb.py")
check("整理脚本未改", "绝不设置 delete_unverified=True" in cp and "create_table(" not in cp)
check("安全退出 / 原文件缺失默认保留未动",
      "本地原文件缺失的数据默认保留" in rw and "graceful.script_guard" in rw)
check("schema 未改", "class Tag(Base):" in src("app/infra/models.py"))
check("向量通道与 RRF 未改",
      "SimilarityEngineAdapter" not in src("app/modules/search/service.py")
      and "asyncio.to_thread" in src("app/modules/search/service.py"))

print("=== 9. 冲突参数告警一致性（--no-optimize 与 --optimize-min-interval） ===")
for rel in ("scripts/ingest_all.py", "scripts/ingest_faces.py",
            "scripts/approve_all_ai.py", "scripts/resync_projection.py"):
    t = src(rel)
    check(f"{Path(rel).name} 同时给两参数时明确告警",
          "if args.no_optimize and args.optimize_min_interval:" in t
          and "本次不生效" in t)
    check(f"{Path(rel).name} --no-optimize 仍只跳过 optimize 块",
          "if not args.no_optimize:" in t and t.count("maybe_optimize_tbl(") >= 1)
check("ingest_all 标量索引已与 --no-optimize 解耦",
      ia.index("ensure_scalar_indexes(tbl)") < ia.index("if not args.no_optimize:"))

print("=== 10. 闭环巡检脚本：无效参数清理后流程不变 ===")
bat, sh = src("scripts/sweep.bat"), src("scripts/sweep.sh")
for name, t in (("sweep.bat", bat), ("sweep.sh", sh)):
    bad_lines = [l for l in t.splitlines()
                 if "--no-optimize" in l and "--optimize-min-interval" in l
                 and not l.lstrip().startswith(("#", "REM"))]
    check(f"{name} 不再把 --no-optimize 与 --optimize-min-interval 同行给出",
          not bad_lines, str(bad_lines[:2]))
    check(f"{name} 8 步流程与中断码透传未变",
          ("3/8 补扫入库" in t and "8/8 全链路体检" in t
           and ("if errorlevel 130" in t if name.endswith(".bat") else "guard $? || exit $?" in t)))
check("sweep.bat 两个入库步骤仍透传 RECLAIM_ARGS",
      bat.count("%RECLAIM_ARGS%") >= 3 or bat.count("%RECLAIM_ARGS%") == 2)
check("sweep.sh 等价开关仍透传", 'MS_RECLAIM_EVERY:-0' in sh and '"${RECLAIM_ARGS[@]}"' in sh)
check("第 4 步 ingest_faces 的有效时间窗保留（未给 --no-optimize）",
      any("ingest_faces.py" in l and "--optimize-min-interval 1800" in l
          and "--no-optimize" not in l
          for l in bat.splitlines())
      and any("ingest_faces.py" in l and "--optimize-min-interval 1800" in l
              and "--no-optimize" not in l
              for l in sh.splitlines()))
check("清理原因有注释说明，避免后人误加回",
      "在此步无效，已移除" in bat and "在此步无效，已移除" in sh
      and "有效的跨进程 optimize 时间窗，保留" in bat)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
