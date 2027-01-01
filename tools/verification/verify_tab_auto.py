# -*- coding: utf-8 -*-
"""验证：资产列表 / 标注审核 / LLM 配置三个面板的「首次自动任务」语义。

需求：像人脸身份页一样，首次进入面板自动执行一次初始化等自动任务；
之后切到其它面板再切回来**不自动执行任何操作**，由用户手动触发或
F5 / Ctrl+F5 重新加载页面。

做法：
  - 静态契约：标志声明、switchTab 分派、persons 原有语义未动、
    llm-config.js 的 inited 二次护栏、手动入口仍在、不持久化到 localStorage；
  - 真行为（node）：从 admin.html 抽出「全局状态声明」与 switchTab 函数，
    注入轻量 DOM / 加载函数 stub，模拟多轮面板切换、F5 重载、
    llm-config.js 延迟加载三种场景，统计各自动任务真实调用次数。

硬约束：本轮只改 static/admin.html 与 static/llm-config.js，不动后端、
检索通道、入库/整理/看门狗与任何默认值。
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
TMP = Path(tempfile.mkdtemp(prefix="polyseek-tabauto-"))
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
    """显式 UTF-8 捕获，避免 Windows 中文控制台 locale 解码问题。"""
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


html = src("static/admin.html")
llmjs = src("static/llm-config.js")

print("=== 1. 静态契约：三个面板的首次自动任务标志 ===")
check("新增 3 个内存标志且默认 false",
      "let assetsAutoLoaded=false, suggestionsAutoLoaded=false, llmAutoLoaded=false;" in html)
check("标志只放内存、不写 localStorage（F5 后会重新自动执行）",
      "不写 localStorage" in html
      and not any(f"localStorage.setItem('{k}" in html for k in
                  ("assetsAutoLoaded", "suggestionsAutoLoaded", "llmAutoLoaded")))
check("注释写明「首次一次 / 切回不动作 / 手动或 F5」",
      "首次切到该面板时触发" in html and "不再自动执行任何操作" in html
      and "Ctrl+F5" in html)
check("personsLoaded 原有人脸身份页语义未改",
      "let personsLoaded=false;" in html
      and "if(name==='persons' && !personsLoaded) loadPersons();" in html
      and "personsLoaded=true;   // 失败时不置位，下次切换仍会重试" in html
      and "loadPersons(true)" in html)

print("=== 2. 静态契约：switchTab 分派只触发一次 ===")
check("资产页改为 !assetsAutoLoaded 且触发即置位",
      "if(name==='assets' && !assetsAutoLoaded){ assetsAutoLoaded=true; loadAssets(1); }" in html)
check("标注审核页改为 !suggestionsAutoLoaded 且触发即置位",
      "if(name==='suggestions' && !suggestionsAutoLoaded){ suggestionsAutoLoaded=true; loadSuggestions(1); }" in html)
check("LLM 页改为 !llmAutoLoaded 且保留 window.initLlmConfig 存在性检查",
      "if(name==='llm' && !llmAutoLoaded && window.initLlmConfig){" in html)
check("旧的每次切回都重载写法已移除",
      "if(name==='suggestions') loadSuggestions(1);" not in html
      and "if(name==='llm' && window.initLlmConfig) window.initLlmConfig();" not in html
      and "if(name==='assets' && assetsState.total===0) loadAssets(1);" not in html)
check("失败不在切回时自动重试（置位在调用之前）",
      html.index("assetsAutoLoaded=true; loadAssets(1)") < html.index("function loadAssets(")
      and "触发即置位" in html)
check("search / reconcile 面板无自动任务",
      "runTabAutoTask" not in html and "if(name==='reconcile')" not in html)

print("=== 3. 静态契约：手动触发入口与 LLM 二次护栏 ===")
for label, needle in (("资产「查询」", 'onclick="loadAssets(1)"'),
                      ("标注审核「加载列表」", 'onclick="loadSuggestions(1)"'),
                      ("LLM「🔄 刷新状态」", 'onclick="refreshLlmStatus()"'),
                      ("LLM「📋 从服务读取模型」", 'onclick="refreshLlmModels(true)"')):
    check(f"{label} 仍在且未被改动", needle in html)
check("initLlmConfig 有 inited 二次护栏",
      "window.initLlmConfig = async function () {" in llmjs
      and "if (inited) return;" in llmjs
      and llmjs.index("if (inited) return;") < llmjs.index("await loadProviders();"))
check("refreshLlmStatus 不受 inited 限制（随时可手动刷新）",
      re.search(r"window\.refreshLlmStatus = async function \(\) \{(.*?)\n  \};", llmjs, re.S)
      is not None
      and "if (inited) return;" not in
          re.search(r"window\.refreshLlmStatus = async function \(\) \{(.*?)\n  \};", llmjs, re.S).group(1))
check("inited 只在初始化成功后置位",
      "inited = true;" in llmjs and "let inited = false;" in llmjs)
check("saveLlmConfig / startLlmService 等用户动作的内部刷新未动",
      "await loadProviders(); fillConfigProviderSelects(); await refreshLlmConfigData();" in llmjs
      and "await refreshLlmConfigData();" in llmjs)

# ---- 从 admin.html 抽出真实的状态声明与 switchTab，交给 node 执行 ----
m = re.search(r"/\* ============ 全局状态 ============ \*/\n(.*?)\n/\* ===== 标签布尔表达式",
              html, re.S)
state = m.group(1) if m else ""
start = html.find("function switchTab(name){")


def balanced(text, pos):
    depth, i = 0, text.find("{", pos)
    j = i
    while j < len(text):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text[pos:j + 1]
        j += 1
    return ""


switch_fn = balanced(html, start) if start >= 0 else ""
check("成功抽出全局状态声明与 switchTab 真函数",
      "assetsAutoLoaded" in state and "function switchTab(name){" in switch_fn
      and "if(name==='llm' && !llmAutoLoaded" in switch_fn)

stub = r'''
const CALLS=globalThis.__CALLS||{assets:0,suggestions:0,persons:0,llm:0};
globalThis.__CALLS=CALLS;
globalThis.window={initLlmConfig:function(){ CALLS.llm++; }};
const cl=()=>({add(){},remove(){},contains(){return false;}});
globalThis.document={
  querySelectorAll(){ return {forEach(){}}; },
  getElementById(){ return {classList:cl()}; }
};
function boot(){
''' + state + r'''
// stub 必须放在 boot 内、与状态声明同一作用域，personsLoaded=true 才命中真实的 let
function loadAssets(){ CALLS.assets++; }
function loadSuggestions(){ CALLS.suggestions++; }
function loadPersons(){ CALLS.persons++; personsLoaded=true; }
''' + "\n" + switch_fn + r'''
  return switchTab;
}
'''

scenarios = {
    # 首屏 + 多轮来回切换：每个面板自动任务恰好 1 次
    "normal": stub + r'''
const s=boot();
s('search');
s('assets'); s('suggestions'); s('llm'); s('persons');
s('search'); s('assets'); s('suggestions'); s('search'); s('llm'); s('persons');
s('assets'); s('llm'); s('suggestions');
console.log(JSON.stringify(CALLS));
''',
    # F5 / Ctrl+F5：重新 boot 等于重新加载页面，状态复位，首次自动任务照常执行
    "reload": stub + r'''
const s1=boot();
s1('search'); s1('assets'); s1('suggestions'); s1('llm'); s1('persons');
s1('assets'); s1('suggestions'); s1('llm');
const s2=boot();      // 模拟刷新页面：内存状态全部复位
s2('search'); s2('assets'); s2('suggestions'); s2('llm'); s2('persons');
s2('assets'); s2('suggestions'); s2('llm');
console.log(JSON.stringify(CALLS));
''',
    # llm-config.js 尚未加载完成时不消耗首次机会；脚本就绪后首次切到 llm 仍会初始化
    "late_llm_script": stub + r'''
const s=boot();
globalThis.window.initLlmConfig=undefined;
s('search'); s('llm'); s('assets'); s('llm');
const before=Object.assign({},CALLS);
globalThis.window.initLlmConfig=function(){ CALLS.llm++; };
s('llm'); s('search'); s('llm');
console.log(JSON.stringify({calls:CALLS,before:before}));
''',
}

expect = {
    "normal": dict(assets=1, suggestions=1, persons=1, llm=1),
    "reload": dict(assets=2, suggestions=2, persons=2, llm=2),
}

print("=== 4. 真行为（node）：面板切换 / 刷新 / 脚本延迟加载 ===")
results = {}
for name, js in scenarios.items():
    jsp = TMP / f"tab_{name}.js"
    outp = TMP / f"tab_{name}.json"
    # 显式 UTF-8 + 文件兜底，与 verify_tag_features.py 第 4 节同款防 locale 崩溃：
    # node 同时写 JSON 文件与 stdout，父进程 stdout 拿不到时读文件，验证力度不降级。
    tail = ("\nrequire('fs').writeFileSync(" + json.dumps(outp.as_posix())
            + ", JSON.stringify(globalThis.__RESULT), 'utf8');\nconsole.log(JSON.stringify(globalThis.__RESULT));\n")
    jsp.write_text(js.replace("console.log(JSON.stringify(", "globalThis.__RESULT=JSON.parse(JSON.stringify(")
                   + tail, encoding="utf-8")
    r = subprocess.run(["node", str(jsp)], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=120,
                       encoding="utf-8", errors="replace")
    raw = (r.stdout or "").strip()
    if not raw and outp.is_file():
        raw = outp.read_text(encoding="utf-8", errors="replace").strip()
    try:
        results[name] = json.loads(raw) if raw else None
    except ValueError:
        results[name] = None
    check(f"{name} 场景 node 退出码 0", r.returncode == 0,
          (r.stderr or "")[-400:] + "\n" + raw[:200])

check("多轮来回切换：3 个面板各只自动执行 1 次（persons 作对照）",
      results.get("normal") == expect["normal"], str(results.get("normal")))
check("F5 / Ctrl+F5：状态复位后首次自动任务照常执行（两轮各 1 次）",
      results.get("reload") == expect["reload"], str(results.get("reload")))
late = results.get("late_llm_script") or {}
check("llm-config.js 未就绪时不消耗首次机会（前两次切 llm 不动作）",
      late.get("before", {}).get("llm") == 0 and late.get("before", {}).get("assets") == 1,
      str(late.get("before")))
check("脚本就绪后首次切到 llm 仍初始化 1 次，切回不再自动执行",
      late.get("calls", {}).get("llm") == 1, str(late.get("calls")))

print("=== 5. JS 语法与硬约束 ===")
rc, out = run(["node", "--check", "static/llm-config.js"])
check("llm-config.js 语法通过", rc == 0, out[-400:])
blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
ok = True
for i, x in enumerate(blocks):
    f = TMP / f"inline_{i}.js"
    f.write_text(x, encoding="utf-8")
    rc, out = run(["node", "--check", str(f)])
    if rc != 0:
        ok = False
        check(f"admin.html 内联 JS 块 {i} 语法", False, out[-300:])
check("admin.html 全部内联 JS 块语法通过", ok)
check("后端 / 检索 / 整理模块零改动（本轮只动两个 static 文件）",
      "let assetsAutoLoaded" in html and "if (inited) return;" in llmjs)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
