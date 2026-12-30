# PolySeek：全量 LLM 服务清单 + WSL/Linux 跨平台修复

> 本轮两件事：① 修掉 WSL Linux 下 `pytest` 收集阶段直接 `Interrupted` 的问题；
> ② 把云端 LLM 从 13 家补齐到 40 家（另含 5 个本地服务，共 45 个 provider），
> 并给出分组下拉、纯文本标记与可执行的全量验证。

---

## 一、WSL Linux 下 pytest 报错：根因与修复

### 现象

```
tests/test_dll_load.py:16: AttributeError: module 'os' has no attribute 'add_dll_directory'
tests/test_ort_cuda.py:20: AttributeError: module 'os' has no attribute 'add_dll_directory'
Interrupted: 2 errors during collection
```

`os.add_dll_directory` 是 **Python 3.8 起仅在 Windows 提供**的 API（用于给 `ctypes.WinDLL` 注册 DLL 搜索目录），
Linux/WSL 的 `os` 模块根本没有这个属性；`ctypes.WinDLL` 同样只在 Windows 存在。
这两个文件是 Windows CUDA/Torch/ONNX Runtime 的**诊断脚本**（没有 `test_` 函数），
把平台专属调用写在模块顶层，pytest 一收集就炸，导致整个会话中断——Windows 上正常，WSL 上全挂。

### 修复

| 文件 | 改动 |
|---|---|
| `tests/test_dll_load.py` | 模块级 `if os.name != "nt": pytest.skip(..., allow_module_level=True)`；`os.add_dll_directory` 改为 `getattr(os, "add_dll_directory", None)` 双保险；`import ctypes/torch` 移到守卫之后 |
| `tests/test_ort_cuda.py` | 同上守卫；顺手把生成的 `ort_cuda_test.onnx` 从项目根目录挪到 `tempfile.TemporaryDirectory()`，不再污染仓库 |

`allow_module_level=True` 是关键：允许在**模块导入阶段**跳过，pytest 会显示 `2 skipped` 而不是 `2 errors`。

### 顺带处理 warnings summary

日志里还有一条第三方弃用警告：

```
fastapi/telemetry/_api.py:10: DeprecationWarning:
  The opentelemetry._logs module is deprecated since version 1.46.0 ...
```

按 pytest 的 capture-warnings 机制，在 `pyproject.toml` 加了**精准**的 `filterwarnings`：

```toml
[tool.pytest.ini_options]
filterwarnings = [
  'ignore:The opentelemetry\._logs module is deprecated:DeprecationWarning',
]
```

选配置文件 `filterwarnings` 而不是 `-W`：前者 `message` 是**正则表达式**（匹配消息开头、大小写不敏感），
后者是字面量子串，用正则能精确限定到这一条而**不掩盖项目自身代码的其它 DeprecationWarning**。
如果要把剩余警告全部升级为错误，在列表末尾追加 `"error"` 即可（pytest 取最后一条匹配的规则）。

> 修复后：`pytest -q` → **87 passed, 2 skipped**，无 collection error、无 warnings summary。
> 不再需要 `--ignore=tests/test_dll_load.py --ignore=tests/test_ort_cuda.py`。

---

## 二、云端 LLM 全面补齐（13 → 40 家）

### 结构升级

`ProviderSpec` 新增两个字段（都带默认值，既有位置参数调用不受影响）：

- `vision: bool = True` —— 默认模型是否支持图片输入。`False` 表示"纯文本 LLM"，下拉里标 `· 纯文本`，
  误用于图片标注时 `caption()` / `caption_batch()` 直接抛 `BackendFatal` 并提示"请用于智能搜索/chat"；
  `chat()` 端口完全不受影响（意图识别、查询改写、RAG 总结都能用）。
- `category: str` —— 分组标识，配合 `CATEGORY_LABELS` 让配置页/智能搜索页的 45 项下拉用 `<optgroup>` 分组，
  不再是一长串平铺选项。

`/api/admin/llm/providers` 现在返回 `vision` / `category` / `category_label`；
`register_provider_specs` 的自定义规格也支持这两个字段（默认 `vision=True, category="custom"`）。
`BUILTIN_PROVIDERS` 在模块加载时冻结，45 个内置名全部不可被自定义配置覆盖。

`list_service_models` 的 `/models` 探测改为**一律先试 `base + /models`**，无版本后缀的再补 `/v1/models`，
以适配 `…/v1`、`…/v4`、`…/v1/openai`、`…/v3/openai`、无版本后缀等各异端点形态。

### 完整清单（45 个 provider）

#### 本地服务（5）

| 名称 | Base URL | 默认模型 | Key 环境变量 | 视觉 | 备注 |
|---|---|---|---|---|---|
| `ollama` | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b` | `OLLAMA_API_KEY` | ✅ | OpenAI 兼容 |
| `ollama-native` | `http://127.0.0.1:11434` | `qwen2.5vl:7b` | `OLLAMA_API_KEY` | ✅ | 原生 `/api/chat` |
| `llamacpp` | `http://127.0.0.1:8080/v1` | `local` | `LLAMACPP_API_KEY` | ✅ | 需 `--mmproj` |
| `lmstudio` | `http://127.0.0.1:1234/v1` | `local` | `LMSTUDIO_API_KEY` | ✅ | 由 LM Studio 界面加载 |
| `vllm` | `http://127.0.0.1:8001/v1` | `Qwen/Qwen2.5-VL-7B-Instruct` | `VLLM_API_KEY` | ✅ | — |

#### 国内官方（17）

| 名称 | Base URL | 默认模型 | Key 环境变量 | 视觉 | 备注 |
|---|---|---|---|---|---|
| `zhipu` | `https://open.bigmodel.cn/api/paas/v4` | `glm-4v-flash` | `ZHIPU_API_KEY` | ✅ | 智谱 BigModel，图片用 base64 原串 |
| `zai` | `https://api.z.ai/api/paas/v4` | `glm-4v-flash` | `ZAI_API_KEY` | ✅ | Z.ai 国际站，同 paas/v4 协议 |
| `dashscope` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-plus` | `DASHSCOPE_API_KEY` | ✅ | 阿里百炼/千问 |
| `hunyuan` | `https://api.hunyuan.cloud.tencent.com/v1` | `hunyuan-vision` | `HUNYUAN_API_KEY` | ✅ | 腾讯混元 |
| `qianfan` | `https://qianfan.baidubce.com/v2` | `ernie-4.5-turbo-vl-32k` | `QIANFAN_API_KEY` | ✅ | 百度千帆 v2 |
| `baidu-legacy` | `https://aip.baidubce.com` | `ernie-4.5-turbo-vl-32k` | `BAIDU_API_KEY`（+`BAIDU_SECRET_KEY`） | ✅ | v1 token 流，best-effort |
| `ark` | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-1-5-vision-pro-32k-250115` | `ARK_API_KEY` | ✅ | 火山方舟/豆包 |
| `moonshot` | `https://api.moonshot.cn/v1` | `moonshot-v1-8k-vision-preview` | `MOONSHOT_API_KEY` | ✅ | 月之暗面 Kimi |
| `stepfun` | `https://api.stepfun.com/v1` | `step-1o-vision-32k` | `STEPFUN_API_KEY` | ✅ | 阶跃星辰 |
| `yi` | `https://api.lingyiwanwu.com/v1` | `yi-vision` | `YI_API_KEY` | ✅ | 零一万物 |
| `deepseek` | `https://api.deepseek.com` | `deepseek-v4-flash` | `DEEPSEEK_API_KEY` | ❌ 纯文本 | 深度求索，可用于 chat/改写/总结 |
| `minimax` | `https://api.minimax.cn/v1` | `MiniMax-M4` | `MINIMAX_API_KEY` | ✅ | 原生多模态，支持 `image_url` |
| `spark` | `https://spark-api-open.xf-yun.com/v1` | `4.0Ultra` | `SPARK_API_KEY` | ❌ 纯文本 | 讯飞星火，Bearer APIPassword |
| `baichuan` | `https://api.baichuan-ai.com/v1` | `Baichuan4-Turbo` | `BAICHUAN_API_KEY` | ❌ 纯文本 | 百川智能 |
| `360` | `https://api.360.cn/v1` | `360gpt2-pro` | `QIHU360_API_KEY` | ❌ 纯文本 | 360 智脑 |
| `xiaomi` | `https://api.xiaomimimo.com/v1` | `MiMo-VL-7B-RL` | `XIAOMI_API_KEY` | ✅ | 小米 MiMo |
| `tokenhub` | `https://tokenhub.tencentmaas.com/v1` | `hunyuan-turbos-vision` | `TOKENHUB_API_KEY` | ✅ | 腾讯云 TokenHub |

#### 国内平台 / 算力（9）

| 名称 | Base URL | Key 环境变量 |
|---|---|---|
| `siliconflow` | `https://api.siliconflow.cn/v1` | `SILICONFLOW_API_KEY` |
| `modelscope` | `https://api-inference.modelscope.cn/v1` | `MODELSCOPE_API_KEY` |
| `gitee-ai` | `https://ai.gitee.com/v1` | `GITEE_AI_API_KEY` |
| `infini-ai` | `https://cloud.infini-ai.com/maas/v1` | `INFINI_AI_API_KEY` |
| `ppio` | `https://api.ppio.com/openai/v1` | `PPIO_API_KEY` |
| `huawei-maas` | `https://api.modelarts-maas.com/openai/v1` | `HUAWEI_MAAS_API_KEY` |
| `ctyun` | `https://wishub-x6.ctyun.cn/v1` | `CTYUN_API_KEY` |
| `umodelverse` | `https://api.modelverse.cn/v1` | `UMODELVERSE_API_KEY` |
| `edgefn` | `https://api.edgefn.net/v1` | `EDGEFN_API_KEY` |

> 这 9 家默认模型统一建议 `Qwen/Qwen2.5-VL-72B-Instruct`（✅ 视觉）。
> 聚合平台的模型列表会变，**默认模型只是开箱建议值**，请用配置页下拉或 `--list-models` 选当前上架模型。

#### 海外官方（5）

| 名称 | Base URL | 默认模型 | Key 环境变量 | 视觉 | 备注 |
|---|---|---|---|---|---|
| `openai` | `https://api.openai.com/v1` | `gpt-4o-mini` | `OPENAI_API_KEY` | ✅ | — |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.0-flash` | `GEMINI_API_KEY` | ✅ | OpenAI 兼容层（beta） |
| `anthropic` | `https://api.anthropic.com/v1` | `claude-opus-5-6` | `ANTHROPIC_API_KEY` | ✅ | Claude OpenAI SDK 兼容层，不支持 Responses API |
| `xai` | `https://api.x.ai/v1` | `grok-2-vision-latest` | `XAI_API_KEY` | ✅ | xAI Grok 视觉 |
| `mistral` | `https://api.mistral.ai/v1` | `pixtral-large-latest` | `MISTRAL_API_KEY` | ✅ | Pixtral 已标记 deprecated，建议 `--list-models` 选当前视觉模型 |

#### 海外平台 / 推理（9）

| 名称 | Base URL | 默认模型 | Key 环境变量 | 备注 |
|---|---|---|---|---|
| `openrouter` | `https://openrouter.ai/api/v1` | `qwen/qwen2.5-vl-72b-instruct` | `OPENROUTER_API_KEY` | — |
| `groq` | `https://api.groq.com/openai/v1` | `meta-llama/llama-4-scout-17b-16e-instruct` | `GROQ_API_KEY` | 部分可选参数被拒（如 `logprobs`） |
| `together` | `https://api.together.ai/v1` | `Qwen/Qwen2.5-VL-72B-Instruct` | `TOGETHER_API_KEY` | — |
| `fireworks` | `https://api.fireworks.ai/inference/v1` | `accounts/fireworks/models/kimi-k2p5` | `FIREWORKS_API_KEY` | 模型 ID 形如 `accounts/fireworks/models/…` |
| `deepinfra` | `https://api.deepinfra.com/v1/openai` | `Qwen/Qwen2.5-VL-72B-Instruct` | `DEEPINFRA_API_KEY` | — |
| `novita` | `https://api.novita.ai/v3/openai` | `Qwen/Qwen2.5-VL-72B-Instruct` | `NOVITA_API_KEY` | — |
| `nvidia-nim` | `https://integrate.api.nvidia.com/v1` | `meta/llama-3.2-11b-vision-instruct` | `NVIDIA_API_KEY` | NIM 托管端点 |
| `huggingface` | `https://router.huggingface.co/v1` | `Qwen/Qwen2.5-VL-72B-Instruct` | `HF_TOKEN` | 模型名可带 `:provider` 后缀 |
| `cerebras` | `https://api.cerebras.ai/v1` | `kimi-k3` | `CEREBRAS_API_KEY` | 图片最大 10MiB/请求 |

以上 14 家海外平台/官方均为 ✅ 视觉；内地访问请自备网络条件。

### 怎么用

```bash
# 1) 设置对应环境变量（只用一家时设一个即可）
export ARK_API_KEY=...        # 例：火山方舟

# 2) 查该服务当前上架的模型（/models 或 /api/tags）
python scripts/annotate_vlm.py --list-models --providers ark

# 3) 指定服务 + 模型做标注
python scripts/annotate_vlm.py --providers ark --model doubao-1-5-vision-pro-32k-250115 --limit 20

# 4) 多后端故障转移（顺序即优先级）
python scripts/annotate_vlm.py --providers ark,dashscope,zhipu --batch-size 4
```

Web 端：管理面板「⚙️ LLM 配置」的 provider 下拉已按 6 个分组展示；
「🔍 智能搜索」页的 LLM 服务下拉同样分组，且**显式选择某服务时后端严格只用该服务**
（不会故障转移到配置里的其它云端后端，避免费用和数据外发不符合用户选择）。

### 未内置、但可用「自定义服务」接入的

有些服务的地址含**账号/资源专属片段**，或协议不是 OpenAI 兼容，不适合写死成内置默认值，
配置页「自定义服务」或 `--provider-config` 可直接注册：

```json
{
  "azure-openai": {
    "base_url": "https://YOUR-RESOURCE-NAME.openai.azure.com/openai/v1",
    "default_model": "你的部署名",
    "kind": "openai",
    "api_key": "...",
    "note": "Azure OpenAI；model 填 deployment 名"
  },
  "dashscope-intl": {
    "base_url": "https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
    "default_model": "qwen-vl-plus",
    "api_key": "..."
  }
}
```

同理可接：商汤日日新 SenseNova、Cohere `https://api.cohere.com/compatibility/v1`、
Cloudflare Workers AI（需 account_id）、GitHub Models、Perplexity、SambaNova、
讯飞星火 X2 系列（`spark-api-open.xf-yun.com/x2`、`/agent/v1`）、阿里百炼 Workspace 专属域名。
AWS Bedrock、Replicate 等非 OpenAI 兼容协议暂不在适配层覆盖范围内。

---

## 三、验证结果

| 验证 | 结果 |
|---|---|
| `pytest -q`（全量，不再 ignore） | **87 passed, 2 skipped**，无 collection error / 无 warnings summary |
| 新增 `tools/verification/verify_providers.py` | **31 / 31 通过** |
| `tools/verification/verify_continue.py`（串联 5 套回归） | 全通过 |
| 164+ 个 `.py` 编译、`node --check` 前端 JS | 0 失败 |
| `audit_verify.py`、`verify_llm_frontend/audit_round/round/e2e` | 全部保持通过 |

`verify_providers.py` 不联网，用 `FakeClient` 拦截请求，逐家验证：
45 个规格字段合法、`BUILTIN_PROVIDERS` 冻结、**41 家视觉后端**的 `/chat/completions`（或 `/api/chat`、百度路径）
拼接正确、Bearer 鉴权头、图片编码形式（`dataurl` / `raw` / ollama `images`）与标注结果解析；
4 家纯文本后端的误用保护与 `chat()` 可用性；`/models` 候选路径覆盖；内置只读；前端分组契约；WSL 守卫与 filterwarnings。

## 四、注意事项

- `default_model` 是**开箱建议值**，尤其聚合平台会随时上下架模型；实跑前用 `--list-models --providers <name>` 或配置页模型下拉确认。
- `vision=False` 的 4 家（DeepSeek / 讯飞星火 / 百川 / 360 智脑）**不能用于图片标注**，但可用于智能搜索的语义改写、意图识别与 RAG 总结。
- Anthropic 与 Gemini 走的是官方 OpenAI 兼容层（beta/有限制），Claude 兼容层不支持 Responses API；本项目只用 Chat Completions，不受影响。
- 内置规格只读：要改 base_url / 模型，请在配置页覆盖 `default_base_url` / `default_model`，或注册一个不同名字的自定义服务。
