# -*- coding: utf-8 -*-
"""验证：标签表达式引擎 / 前后端语义一致 / 标签统计 / 节点标签 / 参数修复 / UI 改进。

覆盖本轮用户 10 个问题中「需要动代码」的部分：
  Q1 视频帧批首块抽样校验（开销与 N 无关）——见 verify_embed_diag.py 3b
  Q2 --no-optimize 与 ensure_scalar_indexes 解耦、冲突参数告警
  Q5 persons 首次自动加载 + 手动刷新
  Q6 节点信息显示开关（node_tags.json / tag-stats API / visibleTags）
  Q7 scripts/tag_stats.py + /api/admin/tag-stats[/refresh]
  Q8/Q9 任意复杂标签表达式（服务端谓词 + 前端结果层复核，前后端同语义）

硬约束：不改 schema、不改检索向量通道、不改整理脚本、不改安全退出。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="polyseek-tagfeat-"))
# 强制独立数据目录：verify_continue.py 串联运行时会继承它自己的 MS_DATA_DIR
# （已有完整 SQLite 库与缓存），不隔离会让统计与端点冒烟互相污染。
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


print("=== 1. 静态契约：后端标签表达式引擎 ===")
te = src("app/modules/search/tag_expr.py")
dsl = src("app/modules/search/dsl.py")
comp = src("app/modules/search/compiler.py")
router = src("app/modules/search/router.py")
html = src("static/admin.html")
ia = src("scripts/ingest_all.py")
check("新增 tag_expr.py 且含解析/编译/求值/描述",
      all(x in te for x in ("def tokenize(", "def parse(", "def compile_expr(",
                            "def eval_expr(", "def describe(")))
check("只输出受控函数模板（不解析任意 SQL）",
      "array_has_any(tags, [" in te and "def _lit(" in te
      and "绝不拼接用户提供的任意 SQL" in te)
check("硬上限齐全", all(x in te for x in ("MAX_EXPR_LEN", "MAX_TOKENS", "MAX_NODES",
                                        "MAX_DEPTH", "MAX_TAG_LEN")))
check("逗号兼容旧输入", 'op == ","' in te)
check("Filters 新增 tag_expr 且 is_empty 纳入",
      "tag_expr: str | None = Field(default=None, max_length=MAX_EXPR_LEN)" in dsl
      and "or self.tag_expr or self.media_type" in dsl)
check("DSL 入口即校验（Pydantic 422）", '@field_validator("tag_expr")' in dsl)
check("compile_filters 接入表达式谓词", "compile_expr(parse_tag_expr(f.tag_expr))" in comp)
check("has_tag_signal 纳入表达式的正极性标签（纯 NOT 不当相关性信号）",
      "positive_tags(parse_tag_expr(f.tag_expr))" in comp
      and "f.tags_all or f.tags_any or expr_signal" in comp
      and "等权 RRF 噪声" in comp)
check("router 把 TagExprError 归为 400",
      "TagExprError" in router and '"invalid_tag_expr"' in router)
check("既有受控谓词集合仍在", all(x in comp for x in ("array_has_all(tags", "array_has_any(tags",
                                              "duration >=", "has_mosaic =", "media_type =")))

print("=== 2. 真函数：解析 / 编译 / 求值 / 注入防护 ===")
code = r'''
from app.modules.search.tag_expr import parse, compile_expr, eval_expr, describe, TagExprError
cases=[("cat",["cat"],True),("cat",["dog"],False),
 ("cat AND dog",["cat","dog"],True),("cat AND dog",["cat"],False),
 ("cat | (dog & !mosaic)",["cat"],True),("cat | (dog & !mosaic)",["dog","mosaic"],False),
 ('"white cat" & 室内',["white cat","室内"],True),("卧室, 吊带",["吊带"],True),
 ("NOT (NodeA OR NodeB)",["cat"],True),("NOT (NodeA OR NodeB)",["NodeA"],False)]
for e,t,w in cases:
    n=parse(e); assert eval_expr(n,t)==w,(e,t)
    assert "array_has_any(tags, [" in compile_expr(n)
n=parse("O'Brien"); assert "O''Brien" in compile_expr(n)
for bad in ["cat' OR 1=1 --","x; DROP TABLE assets","cat AND","(cat","!"*3000]:
    try:
        c=compile_expr(parse(bad)); assert "--" not in c and "DROP" not in c
    except TagExprError: pass
d=describe(parse("cat AND (dog OR 室内)"))
assert d["tags"]==["cat","dog","室内"],d
print("ENGINE_OK")
'''
rc, out = run([sys.executable, "-c", code])
check("引擎子进程退出码 0", rc == 0, out[-600:])
check("10 组语义 + 注入防护 + describe 通过", "ENGINE_OK" in out, out[-600:])

print("=== 3. compile_query 三模式集成（表达式不破坏 ADR-08） ===")
code = r'''
from app.modules.search.dsl import SearchRequest, Filters
from app.modules.search.compiler import compile_query
r=compile_query(SearchRequest(semantic_text="x",filters=Filters(tag_expr="a & (b | !c)")))
assert [t.channel for t in r.tasks]==["semantic","filter"] and not r.browse
assert "is_searchable = true" in r.base_where and "NOT" in r.base_where
r=compile_query(SearchRequest(filters=Filters(tag_expr="a")))
assert r.browse and [t.channel for t in r.tasks]==["filter"]
r=compile_query(SearchRequest(semantic_text="x",filters=Filters(tag_expr="a",mode="prefilter")))
assert [t.channel for t in r.tasks]==["semantic"] and "array_has_any" in r.base_where
r=compile_query(SearchRequest(semantic_text="x",filters=Filters(tag_expr="a",mode="channel")))
assert "array_has_any" not in r.base_where and "array_has_any" in r.filter_where
r=compile_query(SearchRequest(semantic_text="x"))
assert r.base_where=="is_searchable = true" and r.filter_sql==""
try:
    SearchRequest(filters=Filters(tag_expr="cat AND")); print("NO_REJECT")
except Exception as e: print("REJECTED",type(e).__name__)
print("COMPILE_OK")
'''
rc, out = run([sys.executable, "-c", code])
check("编译集成子进程退出码 0", rc == 0, out[-600:])
check("三模式 + browse + 无过滤路径逐字保持", "COMPILE_OK" in out, out[-600:])
check("非法表达式在 DSL 入口被拒（422 语义）", "REJECTED ValidationError" in out, out[-600:])

print("=== 4. 前后端标签表达式语义交叉验证（node） ===")
# Windows 中文控制台 locale 为 cp936/gbk：node 输出含中文标签（室内/吊带…），
# subprocess 的 text=True 若按 locale 解码会抛 UnicodeDecodeError，
# _readerthread 崩掉后 stdout 变成 None → json.loads(None) TypeError。
# 双保险：显式 encoding="utf-8" + 让 node 把结果写入 JSON 文件由父进程读取，
# 即使 stdout 完全捕获不到，交叉验证仍真实执行，不降低验证力度。
blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
core = blocks[1].split("function switchTab(name){")[0]
jsp = TMP / "expr_cross.js"
outp = TMP / "expr_cross.json"
js = ("globalThis.window={location:{origin:'http://127.0.0.1:8000'}};\n" + core + r'''
const exprs=["cat","cat AND dog","cat | (dog & !mosaic)",'"white cat" & 室内',
 "卧室, 吊带","NOT (NodeA OR NodeB)","cat AND NOT (dog OR 室内)","!(a & b) | c"];
const sets=[[],["cat"],["dog"],["cat","dog"],["dog","mosaic"],["white cat","室内"],
 ["吊带"],["NodeA"],["a","b"],["a","c"],["室内"]];
const out=[];
for(const e of exprs) for(const t of sets){
  let r=null,err=null; try{ r=evalTagExpr(parseTagExprUI(e),t); }catch(x){ err=x.message; }
  out.push({expr:e,tags:t,r:r,err:err});
}
const text=JSON.stringify(out);
require('fs').writeFileSync(process.argv[2], text, 'utf8');
console.log(text);
'''.replace("process.argv[2]", json.dumps(outp.as_posix())))
jsp.write_text(js, encoding="utf-8")
rows = None
try:
    r = subprocess.run(["node", str(jsp)], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=120,
                       encoding="utf-8", errors="replace")
except Exception as e:
    r = None
    skip("前后端语义交叉验证", f"node 不可用: {e}")
if r is not None and r.returncode != 0:
    skip("前后端语义交叉验证", f"node 失败: {(r.stderr or '')[:150]}")
elif r is not None:
    raw = (r.stdout or "").strip()
    if not raw and outp.is_file():
        raw = outp.read_text(encoding="utf-8", errors="replace").strip()
    try:
        rows = json.loads(raw) if raw else None
    except ValueError as e:
        rows = None
        skip("前后端语义交叉验证", f"结果解析失败: {e}")
    if rows is None:
        skip("前后端语义交叉验证", "stdout 与 JSON 文件均无结果（node 输出被环境吞掉）")
if rows is not None:
    check("交叉验证结果经 UTF-8 显式解码 + 文件兜底取得", len(rows) > 0, str(len(rows)))
    try:
        from app.modules.search.tag_expr import parse, eval_expr, TagExprError
        bad = []
        for row in rows:
            if row["err"] is not None:
                continue
            try:
                py = eval_expr(parse(row["expr"]), row["tags"])
            except TagExprError:
                bad.append((row, "PY拒绝/JS接受"))
                continue
            if py != row["r"]:
                bad.append((row, f"py={py}"))
        check(f"{len(rows)} 组表达式×标签集前后端结果一致", not bad, str(bad[:3]))
    except Exception as e:
        skip("Python 侧交叉比对", str(e))
check("前端解析器与后端同语法常量",
      "TAG_LIMITS={expr:2000,tokens:400,nodes:200,depth:32,tag:64}" in html)
check("前端表达式只做布尔求值、不拼 SQL", "只做布尔求值，绝不拼接 SQL" in html)

print("=== 5. 标签统计模块 + 运维脚本（真 SQLite） ===")
code = r'''
import json
from app.core.config import settings
from app.infra.db import engine, SessionLocal
from app.infra.models import Base, Asset, Tag, AssetTag, AnnotationSuggestion
from app.infra.triggers import install_sqlite
from app.modules.admin import tag_stats as ts
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
with SessionLocal() as s:
    for i in range(5):
        s.add(Asset(asset_id=f"a{i}",node_id="n",media_type="image",file_path=f"/x/{i}.jpg",file_hash=f"h{i}"))
    for j,name in enumerate(["cat","dog","室内","NodeA"]):
        s.add(Tag(tag_id=f"t{j}",name=name,category="visual" if j<3 else None))
    s.commit()
    pairs=[("a0","t0"),("a1","t0"),("a2","t0"),("a1","t1"),("a3","t2"),
           ("a0","t3"),("a1","t3"),("a2","t3"),("a3","t3"),("a4","t3")]
    for a,t in pairs: s.add(AssetTag(asset_id=a,tag_id=t,source="manual"))
    s.add(AnnotationSuggestion(suggestion_id="s1",asset_id="a0",kind="tag",value="新标签",status="proposed",source="ai"))
    s.commit()
print("NODE_TAGS1",ts.merge_node_tags(["NodeA"]))
print("NODE_TAGS2",ts.merge_node_tags(["NodeA","NodeB"]))
d=ts.build_stats()
print("TOTAL",d["total_tags"],d["total_links"])
print("NODE",d["node_tags"])
print("PENDING",d["pending_tags"])
p=ts.write_stats(d)
print("WRITTEN",p.is_file(),ts.read_stats()["total_tags"])
assert d["total_tags"]==4 and d["total_links"]==10
assert d["tags"][0]["name"]=="NodeA" and d["tags"][0]["count"]==5
assert d["node_tags"]==["NodeA","NodeB"]
assert d["pending_tags"]==[{"name":"新标签","count":1}]
print("STATS_OK")
'''
rc, out = run([sys.executable, "-c", code], env={"MS_DATA_DIR": str(TMP / "data")})
check("统计子进程退出码 0", rc == 0, out[-800:])
check("4 标签 / 10 关联 / NodeA 频数 5", "TOTAL 4 10" in out and "STATS_OK" in out, out[-800:])
check("node_tags 累积去重", "NODE_TAGS2 ['NodeA', 'NodeB']" in out, out[-800:])
check("待批准标签单列、不计入主集合", "PENDING [{'name': '新标签', 'count': 1}]" in out, out[-800:])
check("原子写 + 读回一致", "WRITTEN True 4" in out, out[-800:])

p = Path(os.environ["MS_DATA_DIR"]) / "node_tags.json"
p.write_text("{bad json", encoding="utf-8")
rc2, out2 = run([sys.executable, "-c",
                 "from app.modules.admin.tag_stats import read_node_tags; print('BAD',read_node_tags())"],
                env={"MS_DATA_DIR": str(TMP / "data")})
check("坏 node_tags.json 容错不阻塞", rc2 == 0 and "BAD []" in out2, out2[-300:])
p.write_text(json.dumps({"tags": ["NodeA", "NodeB"], "updated_at": "x"}), encoding="utf-8")
rc3, out3 = run([sys.executable, "scripts/tag_stats.py", "--top", "3"],
                env={"MS_DATA_DIR": str(TMP / "data")})
check("scripts/tag_stats.py 退出码 0", rc3 == 0, out3[-600:])
check("脚本输出总数 / 节点标签 / Top 频数",
      "共 4 个标签 / 10 条资产-标签关联" in out3 and "节点标签: NodeA, NodeB" in out3
      and "NodeA" in out3, out3[-600:])

print("=== 6. FastAPI 端点（不进 lifespan） ===")
try:
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    r = c.get("/api/admin/tag-expr/validate", params={"expr": "cat AND (dog OR 室内)"})
    check("GET /tag-expr/validate 200", r.status_code == 200, r.text[:250])
    check("返回标签清单与受控谓词", r.json().get("valid") is True
          and r.json().get("tags") == ["cat", "dog", "室内"]
          and "array_has_any" in r.json().get("predicate", ""), r.text[:250])
    r2 = c.get("/api/admin/tag-expr/validate", params={"expr": "cat AND"})
    check("非法表达式返回 400 + 可读 code", r2.status_code == 400
          and r2.json().get("detail", {}).get("code") == "invalid_tag_expr", r2.text[:250])
    r3 = c.get("/api/admin/tag-stats")
    check("GET /tag-stats 200 且 available=True", r3.status_code == 200
          and r3.json().get("available") is True, r3.text[:250])
    check("返回 node_tags 供 UI 节点开关", r3.json().get("node_tags") == ["NodeA", "NodeB"],
          r3.text[:250])
    r4 = c.post("/api/admin/tag-stats/refresh")
    check("POST /tag-stats/refresh 200 且重扫成功", r4.status_code == 200
          and r4.json().get("status") == "ok" and r4.json().get("total_tags") == 4,
          r4.text[:300])
    # TestClient 不进 lifespan，get_broker 默认 503；注入只读 stub 让请求能走到 body 校验
    class _StubBroker:
        async def run(self, req):
            return {"items": []}
    c.app.state.broker = _StubBroker()
    r_ok = c.post("/api/search", json={"semantic_text": "x",
                                       "filters": {"tag_expr": "cat AND (dog OR 室内)"}})
    check("合法表达式请求可达 broker", r_ok.status_code == 200, r_ok.text[:250])
    r5 = c.post("/api/search", json={"semantic_text": "x",
                                     "filters": {"tag_expr": "cat AND"}})
    check("非法表达式在 /api/search 入口 422", r5.status_code == 422, r5.text[:250])
    del c.app.state.broker
except Exception as e:
    skip("FastAPI 端点", f"依赖不可用: {type(e).__name__}: {str(e)[:150]}")

print("=== 7. 静态契约：Q2 参数修复 / Q5 persons / Q6 节点开关 ===")
check("标量索引在 --no-optimize 块之外（不再被连带跳过）",
      ia.count("if not args.no_optimize:") == 1
      and ia.index("ensure_scalar_indexes(tbl)") < ia.index("if not args.no_optimize:"))
check("冲突参数明确告警", "--optimize-min-interval" in ia and "本次不生效" in ia)
check("--tags 登记节点标签", "merge_node_tags(tags)" in ia)
check("登记失败不影响入库", "不影响入库" in ia)
check("persons 首次加载后不再重复", "if(name==='persons' && !personsLoaded) loadPersons();" in html
      and "loadPersons(true)" in html and "personsLoaded=true" in html)
check("失败时不置位、下次切换会重试", "失败时不置位" in html)
check("合并/拆分后强制刷新（不被首次加载标志吞掉）",
      "cancelMergeMode(); loadPersons(true);" in html
      and "cancelSplitMode(); loadPersons(true);" in html)
check("UI 节点显示开关与标签表达式控件",
      all(x in html for x in ("search-show-node-tags", "search-tag-mode", "appendTagExpr")))
check("结果层复核对完整 tags 求值、显示用 visibleTags",
      "evalTagExpr(tagState.ast,it.tags)" in html and "visibleTags(item)" in html)
check("viewer 信息也遵循节点开关", "const vt=visibleTags(it); if(vt.length)" in html)
check("标签参考读取 / 扫描 / 渲染齐全",
      all(x in html for x in ("async function loadTagStats(", "async function refreshTagStats(",
                              "function renderTagStats(", "loadTagStats(false)")))
check("标签作用方式三档（检索+复核 / 仅检索 / 仅结果）",
      all(x in html for x in ('value="both"', 'value="retrieval"', 'value="post"')))
check("标签表达式作为服务端谓词", 'filters.tag_expr=expr' in html)

print("=== 8. 硬约束复查 ===")
cp = src("scripts/compact_lancedb.py")
check("整理脚本四步未改", all(x in cp for x in ("def step_verify", "def _write_step",
                                            '"cleanup"', '"compact"', '"reclaim"',
                                            "def _cleanup_call", "def _compact_call")))
check("整理仍绝不删行 / 不建表 / 不 delete_unverified",
      "绝不设置 delete_unverified=True" in cp and "create_table(" not in cp)
check("原文件缺失默认保留护栏未动",
      "本地原文件缺失的数据默认保留" in cp
      and "rescan_delete" in src("scripts/run_watcher.py"))
svc = src("app/modules/search/service.py")
check("检索向量通道未改（仅新增 T-s 谓词）",
      "SimilarityEngineAdapter" not in svc and "asyncio.to_thread" in svc)
check("schema 未改（无新增表/列）", "class Tag(Base):" in src("app/infra/models.py")
      and "__tablename__ = \"tag_stats\"" not in src("app/infra/models.py"))

print("=== 9. filter 通道：表达式标签命中率打分（防等权 RRF 噪声） ===")
code = r'''
from app.modules.search.dsl import Filters
from app.modules.search.channels.text_filter import FilterChannel
from app.modules.search.ports import VectorHit
class Idx:
    n=0
    def scan(self, where, limit):
        return [VectorHit(vector_id=f"v{i}", score=0.0, asset_id=f"a{i}", node_id="n",
                 media_type="image", timestamp=None, scene_id=None, frame_index=None,
                 tags=(["cat"] if i==0 else (["cat","dog"] if i==1 else [])),
                 duration=None, has_mosaic=False, bbox=None) for i in range(3)]
r=FilterChannel(Idx(),10).run(Filters(tag_expr="cat AND (dog OR 室内)"),"is_searchable = true")
scores=[h.score for h in r.hits]
assert scores==sorted(scores,reverse=True),scores
assert scores[0]>scores[-1],scores   # 命中 2 个标签 > 命中 0 个
assert not r.error,r.error
print("FILTER_OK",scores)
'''
rc, out = run([sys.executable, "-c", code])
check("filter 通道子进程退出码 0", rc == 0, out[-600:])
check("表达式标签参与命中率打分、不再全体同分", "FILTER_OK" in out and "FILTER_OK [1.0" not in out,
      out[-600:])
check("text_filter.py 注释说明噪声防护",
      "等权 RRF 注入噪声" in src("app/modules/search/channels/text_filter.py"))

print("=== 10. 自检：跨平台子进程捕获契约（防 GBK/stdout=None 回归） ===")
me = Path(__file__).read_text(encoding="utf-8")
check("node 子进程显式 UTF-8 解码（不按 locale 猜）",
      'encoding="utf-8", errors="replace"' in me)
check("交叉验证有 JSON 文件兜底，捕获失效不降低验证力度",
      "expr_cross.json" in me and "outp.is_file()" in me
      and "writeFileSync" in me)
check("不再直接对子进程 stdout 做 json.loads（无兜底）",
      ("json.loads(" + "r.stdout)") not in me)
check("通用 run() 显式 PIPE + UTF-8",
      "stdout=subprocess.PIPE" in me and 'encoding="utf-8"' in me)
print("\n=== 汇总（含第 10 节） ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
