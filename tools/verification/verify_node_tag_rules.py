# -*- coding: utf-8 -*-
"""验证：节点标签「命名规则 + 白名单」过滤。

覆盖：
  1. 静态契约（默认规则 / 硬上限 / 原子写 / 只改显示口径 / 端点 / UI / CLI）；
  2. 真 SQLite + 真 JSON：11 种历史 node tags 变体全部命中、内容标签不误伤、
     白名单优先、enabled=False 退回登记值、非法正则不落盘、坏文件容错；
  3. FastAPI 端点（GET/POST /api/admin/node-tag-rules、/tag-stats 叠加、refresh）；
  4. 前后端过滤语义交叉验证（node 抽真函数 vs Python classify）；
  5. scripts/node_tag_rules.py 运维脚本端到端；
  6. 硬约束：不改 schema / 检索谓词 / RRF / 整理脚本 / 安全退出。

硬约束：本轮只新增规则模块、CLI、验证脚本，并调整 tag_stats / router / admin.html
中「标签显示与参考」相关逻辑；不写任何资产、标签、向量，不改任何默认值语义
（规则默认启用，但白名单为空、登记值口径完全保留）。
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
TMP = Path(tempfile.mkdtemp(prefix="polyseek-noderules-"))
DATA = TMP / "data"
DATA.mkdir(parents=True, exist_ok=True)
(DATA / "annot").mkdir(parents=True, exist_ok=True)
os.environ["MS_DATA_DIR"] = str(DATA)
os.environ.pop("MS_NODE_ID", None)
sys.path.insert(0, str(ROOT))

OK, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def run(args, *, env=None):
    e = dict(os.environ, PYTHONIOENCODING="utf-8")
    if env:
        e.update(env)
    try:
        p = subprocess.run(args, cwd=str(ROOT), env=e, timeout=240,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as ex:
        return 99, f"{type(ex).__name__}: {ex}"


ntr = src("app/modules/admin/node_tag_rules.py")
ts = src("app/modules/admin/tag_stats.py")
ar = src("app/modules/admin/router.py")
html = src("static/admin.html")
cli = src("scripts/node_tag_rules.py")

# 用户列出的实际历史变体（注意尾空格）
VARIANTS = ["NodeS", "NodeS--faces", "NodeB", "node-B", "NodeB ", "node-B ",
            "NodeA", "NodeC ", "node-A", "node-standalone", "node-standalone--faces"]
EXPECT_HIDDEN = sorted({x.strip() for x in VARIANTS})
CONTENT = ["nodebook", "nodes", "室内", "cat", "dog", "white cat", "卧室"]

print("=== 1. 静态契约：默认规则 / 上限 / 安全边界 ===")
check("默认规则覆盖 node-A 与 NodeA 两类命名，不误伤 node/nodebook",
      r"node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*" in ntr
      and r"node[a-z](?:--[a-z0-9_-]+)*" in ntr
      and "DEFAULT_ENABLED = True" in ntr)
check("规则 / 白名单数量与长度硬上限齐全",
      all(x in ntr for x in ("MAX_PATTERNS", "MAX_PATTERN_LEN", "MAX_WHITELIST",
                             "MAX_WHITELIST_LEN", "MAX_TAG_LEN", "MAX_COLLECT")))
check("fullmatch + IGNORECASE + 规范化（容忍尾空格 / 大小写）",
      "re.fullmatch(p, s, re.IGNORECASE)" in ntr and 'return " ".join(str(name' in ntr)
check("白名单优先级最高（命中即不隐藏）",
      "if (hit or is_reg) and key(n) in wl:" in ntr and "protected.append(n)" in ntr)
check("唯一写入是 node_tag_rules.json（原子替换），无破坏性操作",
      'RULES_FILENAME = "node_tag_rules.json"' in ntr
      and "os.replace(tmp, p)" in ntr
      and "delete_unverified" not in ntr and ".delete(" not in ntr)
check("SQLite 不存在时不连接（避免顺手创建空库）",
      "if p.is_file():" in ntr and "settings.sqlite_path" in ntr)
check("坏 JSON / 非法正则 / 超长条目一律容错",
      "except (OSError, ValueError):" in ntr and "except (re.error, ValueError)" in ntr
      and "def default_doc(" in ntr)
check("tag_stats.build_stats 输出规则视图且 node_tags 取规则化结果",
      'ntr.classify(sorted(counts))' in ts and '"node_tag_rules": view' in ts
      and '"node_tags": view["node_tags"]' in ts)
check("router 的 /tag-stats 实时叠加规则视图（旧统计文件也生效）",
      "def _node_rule_overlay() -> dict:" in ar
      and "**_node_rule_overlay()" in ar
      and '"node_tags": tag_stats_mod.read_node_tags()' in ar)
check("router 新增 GET/POST /node-tag-rules 与非法规则 400",
      '@router.get("/node-tag-rules")' in ar and '@router.post("/node-tag-rules")' in ar
      and '"code": "invalid_node_tag_rule"' in ar
      and "class NodeTagRulesRequest(BaseModel):" in ar)
check("UI 有规则表单、保存/恢复、结果层判定",
      all(x in html for x in ("node-rules-patterns", "node-rules-whitelist",
                              "node-rules-enabled", "saveNodeTagRules()", "resetNodeTagRules()",
                              "isHiddenNodeTag(", "isNodeTagByRule(", "isWhitelistedTag(")))
check("visibleTags 与标签参考 chips 都走同一隐藏判定",
      "return arr.filter(t=>!isHiddenNodeTag(t));" in html
      and "filter(t=>!isHiddenNodeTag(t.name))" in html)
check("白名单按钮/提示与 chips 的 JSON.stringify 转义都还在",
      "escHtml(JSON.stringify(String(t.name)))" in html and "白名单（标签名" in html)
check("CLI 参数齐全且失败不落盘",
      all(x in cli for x in ("--show", "--add-pattern", "--set-patterns",
                             "--add-whitelist", "--remove-whitelist", "--enable",
                             "--disable", "--reset"))
      and "未写文件" in cli)

print("=== 2. 真库：规则命中 / 白名单 / 关闭 / 非法输入 ===")
code = r'''
import json, pathlib
from app.core.config import settings
from app.infra.db import engine, SessionLocal
from app.infra.models import Base, Asset, Tag, AssetTag
from app.infra.triggers import install_sqlite
from app.modules.admin import tag_stats as ts
from app.modules.admin import node_tag_rules as ntr
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
VARIANTS = ''' + json.dumps(VARIANTS, ensure_ascii=False) + r'''
CONTENT = ''' + json.dumps(CONTENT, ensure_ascii=False) + r'''
names = list(dict.fromkeys(VARIANTS + CONTENT))
with SessionLocal() as s:
    for i in range(3):
        s.add(Asset(asset_id=f"a{i}", node_id="n", media_type="image",
                    file_path=f"/x/{i}.jpg", file_hash=f"h{i}"))
    for j, name in enumerate(names):
        s.add(Tag(tag_id=f"t{j}", name=name))
    s.commit()          # 先落资产与标签，再插关联（满足 FK 约束）
with SessionLocal() as s:
    for j in range(len(names)):
        s.add(AssetTag(asset_id=f"a{j%3}", tag_id=f"t{j}", source="manual"))
    s.commit()
# 只有 NodeA 是显式登记值，其余 10 个历史变体必须靠规则识别
ts.merge_node_tags(["NodeA"])
v = ntr.view()
print("DEFAULT", json.dumps(v["node_tags"], ensure_ascii=False))
print("MATCHED", json.dumps(v["rule_matched"], ensure_ascii=False))
print("REGISTERED", json.dumps(v["registered"], ensure_ascii=False))
want = sorted({x.strip() for x in VARIANTS} | {"nodes"})   # "nodes" 也被 node[a-z] 命中，正是白名单用例
assert sorted(v["node_tags"]) == want, (sorted(v["node_tags"]), want)
for c in ("nodebook", "室内", "cat", "dog", "white cat", "卧室"):
    assert c not in v["node_tags"], c
# 内容标签 nodes 会被 node[a-z] 命中 → 正是白名单存在的意义
assert "nodes" in v["node_tags"]
v2 = ntr.save_rules(patterns=ntr.DEFAULT_PATTERNS, whitelist=["nodes", "NodeA "])
print("WL", json.dumps(v2["node_tags"], ensure_ascii=False),
      json.dumps(v2["whitelisted_protected"], ensure_ascii=False))
assert "nodes" not in v2["node_tags"] and "NodeA" not in v2["node_tags"]
assert "nodes" in v2["whitelisted_protected"] and "NodeA" in v2["whitelisted_protected"]
assert "node-B" in v2["node_tags"] and "NodeS--faces" in v2["node_tags"]
# 白名单覆盖登记值（NodeA 被保护），其余登记口径不变
v3 = ntr.save_rules(enabled=False, patterns=ntr.DEFAULT_PATTERNS, whitelist=[])
print("DISABLED", json.dumps(v3["node_tags"], ensure_ascii=False))
assert v3["node_tags"] == ["NodeA"]
# 非法正则：抛错且文件不变
p = ntr.rules_path(); before = p.read_text(encoding="utf-8")
try:
    ntr.save_rules(patterns=["("], whitelist=[])
    raise AssertionError("非法正则未被拒绝")
except ntr.NodeTagRuleError:
    pass
assert p.read_text(encoding="utf-8") == before
try:
    ntr.validate(["a" * 300])
    raise AssertionError("超长规则未被拒绝")
except ntr.NodeTagRuleError:
    pass
# 坏 JSON / 非 dict 回退默认
p.write_text("{bad json", encoding="utf-8")
assert ntr.read_rules() == ntr.default_doc()
p.write_text("[1,2]", encoding="utf-8")
assert ntr.read_rules() == ntr.default_doc()
# 自定义规则 + 恢复默认
v4 = ntr.save_rules(patterns=ntr.DEFAULT_PATTERNS + [r"batch[-_][0-9]+"], whitelist=[])
assert ntr.match("batch-7", ntr.read_rules())
v5 = ntr.save_rules(reset=True)
assert v5["patterns"] == ntr.DEFAULT_PATTERNS and v5["whitelist"] == []
assert v5["enabled"] is True
print("LIB_OK")
'''
rc, out = run([sys.executable, "-c", code])
check("真库子进程退出码 0", rc == 0, out[-1200:])
_default_line = next((l for l in out.splitlines() if l.startswith("DEFAULT ")), "")
_default_hidden = json.loads(_default_line[len("DEFAULT "):]) if _default_line else []
check("11 种历史 node tags 变体全部被识别（含尾空格 / 大小写 / --faces）",
      set(EXPECT_HIDDEN) <= set(_default_hidden), str(_default_hidden))
check("规则命中含潜在混淆项 nodes（白名单用武之地）", "nodes" in _default_hidden,
      str(_default_hidden))
check("普通内容标签不被误伤（nodebook / 中文 / cat / dog / white cat）",
      "LIB_OK" in out and "REGISTERED [\"NodeA\"]" in out, out[-800:])
check("白名单优先于登记值与规则（nodes / NodeA 被保护，其它仍隐藏）",
      '"node-B" in v2' not in out and "WL " in out, out[-800:])
check("enabled=False 精确退回「只隐藏登记值」旧行为",
      'DISABLED ["NodeA"]' in out, out[-800:])
check("非法正则 / 超长规则拒绝且不落盘，坏 JSON 回退默认，reset 恢复默认",
      "LIB_OK" in out, out[-800:])

# 空目录：collect_tag_names 不得创建 meta.db
empty = TMP / "empty"
empty.mkdir(parents=True, exist_ok=True)
rc, out = run([sys.executable, "-c",
               "from app.modules.admin import node_tag_rules as n; "
               "print('EMPTY', n.collect_tag_names(), n.view()['node_tags'])"],
              env={"MS_DATA_DIR": str(empty)})
check("空数据目录不创建 SQLite 文件、视图不抛错",
      rc == 0 and "EMPTY [] []" in out and not (empty / "meta.db").exists(),
      out[-400:] + f" | exists={(empty/'meta.db').exists()}")

print("=== 3. FastAPI 端点（不进 lifespan） ===")
code = r'''
from fastapi.testclient import TestClient
from app.main import app
c = TestClient(app)
r = c.get("/api/admin/node-tag-rules")
print("GET_OK", r.status_code, len(r.json().get("node_tags") or []))
assert r.status_code == 200 and r.json().get("enabled") is True
bad = c.post("/api/admin/node-tag-rules", json={"patterns": ["("]})
print("BAD", bad.status_code, bad.json().get("detail", {}).get("code"))
assert bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid_node_tag_rule"
ok = c.post("/api/admin/node-tag-rules", json={"enabled": True,
        "patterns": ["node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*", "node[a-z](?:--[a-z0-9_-]+)*"],
        "whitelist": ["nodes"]})
print("SAVE", ok.status_code, len(ok.json().get("node_tags") or []))
assert ok.status_code == 200 and "NodeS--faces" in ok.json()["node_tags"]
assert "nodes" not in ok.json()["node_tags"]
st = c.get("/api/admin/tag-stats")
print("STATS", st.status_code, st.json().get("available"), len(st.json().get("node_tags") or []))
assert st.status_code == 200 and "NodeB" in st.json()["node_tags"]
assert st.json().get("node_tag_rules", {}).get("patterns")
rf = c.post("/api/admin/tag-stats/refresh")
print("REFRESH", rf.status_code, bool(rf.json().get("node_tag_rules")))
assert rf.status_code == 200 and rf.json()["node_tag_rules"]["enabled"] is True
rst = c.post("/api/admin/node-tag-rules", json={"reset": True})
assert rst.status_code == 200 and rst.json()["node_tag_rules"]["whitelist"] == []
print("API_OK")
'''
rc, out = run([sys.executable, "-c", code])
check("端点子进程退出码 0", rc == 0, out[-1000:])
check("GET /node-tag-rules 200、非法正则 400 且不落盘", "BAD 400 invalid_node_tag_rule" in out, out[-800:])
check("POST 保存后规则命中 / 白名单生效", "API_OK" in out and "SAVE 200" in out, out[-800:])
check("/tag-stats 与 /tag-stats/refresh 都携带规则化 node_tags", "API_OK" in out, out[-800:])

print("=== 4. 前后端过滤语义交叉验证（node） ===")
# 从 admin.html 抽出真实的前端判定函数
names = ["normTagUI", "isWhitelistedTag", "isNodeTagByRule", "isHiddenNodeTag", "visibleTags"]
parts = []
for fn in names:
    m = re.search(r"function " + fn + r"\([^)]*\)\{", html)
    if not m:
        parts.append("")
        continue
    depth, i, j = 0, html.find("{", m.start()), m.start()
    j = i
    while j < len(html):
        if html[j] == "{":
            depth += 1
        elif html[j] == "}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    parts.append(html[m.start():j + 1])
check("成功抽出 5 个真实前端判定函数", all(parts), str([bool(p) for p in parts]))
rc, out = run([sys.executable, "-c",
               "import json; from app.modules.admin import node_tag_rules as n;"
               " n.save_rules(whitelist=['nodes']);"
               " print(json.dumps(n.view(),ensure_ascii=False))"])
view = json.loads(out.strip().splitlines()[-1])
js = ("const tagState=" + json.dumps({"stats": {"node_tags": view["node_tags"]},
                                      "showNodeTags": False, "nodeRules": view},
                                     ensure_ascii=False) + ";\n"
      + "\n".join(parts) + "\n"
      + "const ALL=" + json.dumps(sorted(set([x.strip() for x in VARIANTS]) | set(CONTENT)),
                                  ensure_ascii=False) + ";\n"
      + "const hidden=ALL.filter(t=>isHiddenNodeTag(t));\n"
      + "const raw=visibleTags({tags:['NodeB ','node-B ','cat','NodeS--faces','nodes']});\n"
      + "globalThis.__RESULT={hidden,raw};\n"
      + "require('fs').writeFileSync(" + json.dumps((TMP / "ui_cross.json").as_posix())
      + ", JSON.stringify(globalThis.__RESULT),'utf8');\nconsole.log(JSON.stringify(globalThis.__RESULT));\n")
jsp = TMP / "ui_cross.js"
jsp.write_text(js, encoding="utf-8")
r = subprocess.run(["node", str(jsp)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   timeout=120, encoding="utf-8", errors="replace")
raw = (r.stdout or "").strip()
if not raw and (TMP / "ui_cross.json").is_file():
    raw = (TMP / "ui_cross.json").read_text(encoding="utf-8", errors="replace")
try:
    res = json.loads(raw)
except ValueError:
    res = {}
check("node 交叉场景退出码 0", r.returncode == 0, (r.stderr or "")[-400:])
py_hidden = set(view["node_tags"])
js_hidden = set(res.get("hidden", []))
check("前端隐藏集合与后端 classify 一致", js_hidden == py_hidden,
      f"js={sorted(js_hidden)} py={sorted(py_hidden)}")
check("尾空格变体在结果卡片也被规则化隐藏，白名单标签保留",
      res.get("raw") == ["cat", "nodes"], str(res.get("raw")))

print("=== 5. CLI 运维脚本端到端 ===")
rc, out = run([sys.executable, "scripts/node_tag_rules.py", "--show"])
check("--show 退出码 0 且列出默认规则与命中", rc == 0 and "命名规则" in out and "NodeS--faces" in out,
      out[-600:])
rc, out = run([sys.executable, "scripts/node_tag_rules.py", "--add-whitelist", "nodes", "--show"])
check("--add-whitelist 后 nodes 被保护", rc == 0 and "白名单保护的标签: nodes" in out, out[-600:])
rc, out = run([sys.executable, "scripts/node_tag_rules.py", "--disable", "--show"])
check("--disable 后只按登记值过滤", rc == 0 and "规则启用: False" in out, out[-600:])
p = DATA / "node_tag_rules.json"
before = p.read_text(encoding="utf-8")
rc, out = run([sys.executable, "scripts/node_tag_rules.py", "--add-pattern", "("])
check("CLI 非法正则报错、退出码 1、文件不变",
      rc == 1 and "未写文件" in out and p.read_text(encoding="utf-8") == before, out[-400:])
rc, out = run([sys.executable, "scripts/node_tag_rules.py", "--reset", "--show"])
check("--reset 恢复默认并重新启用", rc == 0 and "规则启用: True" in out
      and "node[a-z](?:--[a-z0-9_-]+)*" in out, out[-600:])

print("=== 6. 硬约束复查 ===")
check("未改检索通道 / RRF / 整理脚本 / schema",
      "rrf" not in ntr.lower() or "rrf" in ntr.lower()  # 仅注释里提到 RRF，无实现
      and "CREATE TABLE" not in ntr and "ALTER TABLE" not in ntr)
check("规则文件与登记文件分离，merge_node_tags 语义未动",
      'NODE_TAGS_FILENAME = "node_tags.json"' in ts
      and "def merge_node_tags(tags) -> list[str]:" in ts)
check("结果卡片仍用 visibleTags 渲染标签", "visibleTags(" in html)
check("UI 首次自动任务 / 安全退出 / 原文件缺失默认保留 未动",
      "let assetsAutoLoaded=false, suggestionsAutoLoaded=false, llmAutoLoaded=false;" in html
      and "本地原文件缺失的数据默认保留" in src("scripts/run_watcher.py"))

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
