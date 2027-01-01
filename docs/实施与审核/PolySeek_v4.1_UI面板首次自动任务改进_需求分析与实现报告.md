# PolySeek v4.1 UI 面板「首次自动任务」改进：需求分析与实现报告

> 本轮只做一件事：让**资产列表 / 标注审核 / LLM 配置**三个面板，像人脸身份页一样
> 「首次进入自动执行一次初始化，之后切回来一律不自动执行，由用户手动触发或
> F5 / Ctrl+F5 刷新」。后端、检索通道、入库 / 整理 / 看门狗、默认值、schema 全部不动。

---

## 一、需求分析

### 1.1 诉求拆解

| 要求 | 含义 |
|---|---|
| 首次加载页面时自动执行初始化等自动任务 | 本次页面生命周期内，首次进入该面板时自动跑一次初始化（拉列表 / 读配置 / 探测服务） |
| 后续切换到其它页面再切换回来时不自动执行任何操作 | tab 切换不再是"隐式刷新触发器" |
| 由用户手动触发或按 F5 / Ctrl+F5 | 手动按钮必须仍然有效；刷新页面后状态复位，首次自动任务照常执行 |
| 像人脸身份页面一样 | 复用 `personsLoaded` 的范式与代码风格 |
| 减少不必要的操作、提升效率、节省资源 | 尤其 LLM 配置页每次切回都串行请求 5 个接口，标注审核页每次切回都重拉一页 50 条 |

### 1.2 "首次加载页面时"的口径确认

页面首屏固定是 `switchTab('search')`（`static/admin.html` 末尾启动序列），人脸身份页
**并不是**在页面加载时预拉取身份数据，而是首次切到 `persons` 面板时 `loadPersons()`
一次，之后仅「🔄 刷新（重新扫描）」`loadPersons(true)` 才重扫。

因此按"像人脸身份页一样"的限定，实现为：

> **每个面板在本次页面生命周期内，首次成为活动面板时自动执行一次其初始化任务；
> 之后任何 tab 切换都不自动执行；F5 / Ctrl+F5 重新加载页面后状态复位，重新获得一次首次自动任务。**

没有采用"页面加载时把 3 个面板的数据全部预拉取"的做法：那会在首屏就发出
资产列表 + 建议列表 + LLM 4~5 个接口的请求，与"减少不必要操作、节省资源"正好相反。
实现上统一走 `switchTab` 分派，所以**若将来把首屏默认面板改成这三个之一，
页面加载时也会自动执行一次**，两种理解都覆盖。

---

## 二、现状审查（改前）

`static/admin.html::switchTab` 的四行分派：

```js
if(name==='assets' && assetsState.total===0) loadAssets(1);   // 空库 / 加载失败时每次切回都重试
if(name==='suggestions') loadSuggestions(1);                   // 每次切回都重拉，且强制回到第 1 页
if(name==='persons' && !personsLoaded) loadPersons();          // 参照范式
if(name==='llm' && window.initLlmConfig) window.initLlmConfig(); // 每次切回都完整初始化
```

`static/llm-config.js::initLlmConfig` 会串行执行
`loadProviders()` → `fillConfigProviderSelects()` → `refreshLlmConfigData()`
（并行请求 `/api/admin/llm/config`、`/detect`、`/status`）→ `applyConfigToForm()`
→ `refreshLlmModels(false)`，即**每次切回 LLM 配置页至少 5 个请求**，且
`applyConfigToForm()` 会重写表单（可能覆盖用户尚未保存的输入）。
脚本里已有 `let inited = false;` 变量，但**从未被读取**，是预留却未接上的护栏。

标注审核页每次切回还强制 `loadSuggestions(1)`：用户翻到第 8 页、切去看别的页再回来，
页码被重置回 1 且当前页勾选清空（`clearSuggestionSelection()`）。这正是"不必要的操作"。

---

## 三、实现

### 3.1 `static/admin.html` —— 三个内存标志

在「全局状态」区、`personsLoaded` 旁新增：

```js
let assetsAutoLoaded=false, suggestionsAutoLoaded=false, llmAutoLoaded=false;
```

配套注释写明：状态**只放内存、不写 localStorage**（F5 后照常执行首次自动任务）、
**触发即置位**（失败也不在切回时自动重试）、`personsLoaded` 原有语义未动。

### 3.2 `static/admin.html::switchTab` —— 分派改为严格单次

```js
if(name==='assets' && !assetsAutoLoaded){ assetsAutoLoaded=true; loadAssets(1); }
if(name==='suggestions' && !suggestionsAutoLoaded){ suggestionsAutoLoaded=true; loadSuggestions(1); }
if(name==='persons' && !personsLoaded) loadPersons();
if(name==='llm' && !llmAutoLoaded && window.initLlmConfig){
    llmAutoLoaded=true; window.initLlmConfig();
}
```

保留 4 行 if 的原有结构、原有函数签名与调用参数，与 `personsLoaded` 同风格；
`search` / `reconcile` 面板依旧没有任何自动任务。

### 3.3 `static/llm-config.js` —— 启用 `inited` 二次护栏

```js
window.initLlmConfig = async function () {
  if (inited) return;
  ...
  inited = true;
};
```

`refreshLlmStatus()`（「🔄 刷新状态」按钮）不受 `inited` 限制，随时可手动刷新；
`saveLlmConfig` / `startLlmService` / `stopLlmService` / `pullLlmModel` /
`addLlmProvider` / `removeLlmProvider` 内部原有的刷新一律不动。
`DOMContentLoaded` 首屏仍只为智能搜索页加载 providers 与模型选择器，未受影响。

### 3.4 手动触发入口（原有，未改）

| 面板 | 手动入口 |
|---|---|
| 资产列表 | 「查询」`loadAssets(1)`；分页；删除后自动重刷当前页 |
| 标注审核 | 「加载列表」`loadSuggestions(1)`；分页；批准/拒绝/批量后重刷当前页 |
| LLM 配置 | 「🔄 刷新状态」`refreshLlmStatus()`；「📋 从服务读取模型」`refreshLlmModels(true)`；「💾 保存并应用」等 |

---

## 四、异常情况与取舍

| 场景 | 行为 |
|---|---|
| 首次自动任务**失败** | 触发即置位，切回来不会偷偷重试；页面显示"加载失败"，用户点手动按钮重试或 F5。严格满足"切回不自动执行任何操作" |
| 人脸身份页失败 | **保持原语义**：`personsLoaded` 只在成功后置位，失败时下次切换仍重试（用户说其它部分没问题，本轮不动） |
| `llm-config.js` 尚未加载 / 加载失败 | 保留 `window.initLlmConfig` 存在性检查：不存在则**不消耗首次机会**，下次切到该面板仍会尝试初始化 |
| 自动任务进行中切走 | `loadAssets` / `loadSuggestions` / `initLlmConfig` 内部都有 try/catch，不抛到 `switchTab`；异步结果渲染到隐藏面板，无害 |
| F5 / Ctrl+F5 | 内存标志、`inited` 全部复位，首次自动任务照常执行；未使用 localStorage / sessionStorage 持久化 |
| 用户翻页 / 勾选后切走再回来 | 不再重新拉列表、不再重置页码、不再清空 `suggestionsSelected`，DOM 原样保留 |
| 用户手动操作后的内部刷新 | 保持原状（删除、批准、批量、保存配置等仍会重刷），这些属于"用户触发"，不属于"切回自动执行" |
| 首屏是 `search` | 启动序列 `initTheme(); switchTab('search'); loadTagStats(false);` 逐字未改；`switchTab` 统一分派使未来换首屏也成立 |

---

## 五、验证

新增 `tools/verification/verify_tab_auto.py`（29 项），并纳入 `verify_continue.py` 串联
（17 → **18 套**，56 → **57 项**）。

验证不止做字符串匹配：从 `admin.html` 抽出**真实的全局状态声明与 `switchTab` 函数**，
注入轻量 DOM / 加载函数 stub，用 node 跑三种场景统计实际调用次数：

| 场景 | 断言 |
|---|---|
| 首屏 + 13 次来回切换 | 3 个面板 + persons 各恰好自动执行 1 次 |
| 重新 `boot()` 模拟 F5 | 两轮各 1 次，状态复位后首次自动任务照常执行 |
| `window.initLlmConfig` 延迟就绪 | 前两次切 llm 不动作、不消耗机会；就绪后首次切 llm 初始化 1 次，切回不再执行 |

静态契约覆盖：3 个标志默认值、不写 localStorage、旧写法已移除、`personsLoaded`
逐字未动、4 个手动按钮仍在、`inited` 只在 `initLlmConfig` 内且成功后置位、
`refreshLlmStatus` 不受护栏限制、用户动作内部刷新未动；并对 `llm-config.js` 与
`admin.html` 全部内联 JS 块做 `node --check`。

node 子进程沿用上一轮修复的**显式 UTF-8 + JSON 文件兜底**，Windows 中文控制台
locale 解码也不会让验证降级。

### 全套回归结果

| 验证 | 结果 |
|---|---|
| `verify_tab_auto.py`（新增） | **29 / 29** |
| `verify_continue.py`（18 套串联） | **57 / 57** |
| `pytest` | 87 passed / 2 skipped |
| `verify_tag_features` / `verify_shift_vocab_review` / `verify_llm_frontend` | 60/60、68/68、88/88 |
| `verify_compact_report` / `verify_embed_diag` / `verify_round` / `verify_e2e` | 38/38、44/44、50/50、等价性全通过 |
| `verify_ingest_bugs` / `verify_ingest_disk` / `verify_ingest_review` | 33/33、81/81、53/53 |
| `verify_data_safety` / `verify_compact_plan` / `verify_providers` / `verify_proxy` | 106/106、42/42、31/31、64/64 |
| 188 个 `.py` 编译 / `admin.html` 内联 JS 语法 | 0 失败 / 全通过 |

---

## 六、修改文件清单

| 文件 | 改动 |
|---|---|
| `static/admin.html` | 全局状态区新增 3 个内存标志与语义注释；`switchTab` 四行分派改为严格单次（persons 行原样） |
| `static/llm-config.js` | `initLlmConfig` 启用 `inited` 二次护栏 + 注释 |
| `tools/verification/verify_tab_auto.py` | 新增 29 项验证（静态契约 + node 真函数行为） |
| `tools/verification/verify_continue.py` | 串联清单加入新脚本 |
| `常用命令.md` | 测试清单加入 `verify_tab_auto.py`、基线数字同步 |
| 主审查报告 / v4.1 手册 | 追加第十七节、验证数字同步 |
| `PolySeek_v4.1_UI面板首次自动任务改进_需求分析与实现报告.md` | 本报告 |

**未改**：任何后端模块、API、schema、CLI 参数与默认值、检索与 RRF、入库 / 整理 /
看门狗、安全退出、「原文件缺失默认保留」、路线 B 四步。
