# app/core/vlm_backends.py
"""多后端 VLM 适配层：本地 + 云端，统一 caption 端口，池化故障转移。

编排层只依赖 caption(image_bytes) -> VlmResult，后端可任意增删替换。
"""
from __future__ import annotations

import base64
import io
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass

import httpx
from PIL import Image

from app.core import proxy_support as ps
from app.core.vlm import VlmResult


# ---------------- JSON 解析（自包含，不依赖 vlm.py 是否已打补丁） ----------------
def extract_json(text: str) -> dict | None:
    if not text:
        return None
    for end in range(len(text) - 1, -1, -1):
        if text[end] != "}":
            continue
        depth = 0
        for start in range(end, -1, -1):
            c = text[start]
            if c == "}":
                depth += 1
            elif c == "{":
                depth -= 1
                if depth == 0:
                    try:
                        d = json.loads(text[start:end + 1])
                    except (json.JSONDecodeError, ValueError):
                        break
                    if isinstance(d, dict) and ("description" in d or "tags" in d):
                        return d
                    break
    return None


def salvage(text: str) -> dict | None:
    m = re.search(r'"description"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if not m:
        return None
    raw = m.group(1)
    try:
        desc = json.loads('"' + raw + '"')
    except (json.JSONDecodeError, ValueError):
        desc = raw
    tags = []
    mt = re.search(r'"tags"\s*:\s*\[(.*?)\]', text, re.S)
    if mt:
        for t in re.findall(r'"((?:[^"\\]|\\.)*)"', mt.group(1)):
            try:
                tags.append(json.loads('"' + t + '"'))
            except (json.JSONDecodeError, ValueError):
                tags.append(t)
    hm = re.search(r'"has_mosaic"\s*:\s*(true|false)', text)
    return {"description": desc, "tags": tags,
            "has_mosaic": (hm.group(1) == "true") if hm else False}


def strip_fence(text: str) -> str:
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    return m.group(1).strip() if m else text.strip()


def parse_result(content: str) -> VlmResult:
    text = strip_fence(content)
    d = extract_json(text) or salvage(text)
    if d is None:
        return VlmResult(description=text, tags=[], has_mosaic=False)
    hm = d.get("has_mosaic", False)
    if isinstance(hm, str):
        hm = hm.strip().lower() == "true"
    tags = [str(t).strip() for t in (d.get("tags") or []) if str(t).strip()]
    return VlmResult(description=str(d.get("description", "")).strip(),
                     tags=list(dict.fromkeys(tags)), has_mosaic=bool(hm))


# ---------------- 错误分类 ----------------
class BackendFatal(RuntimeError):
    """鉴权/余额/模型不存在：该后端本次运行内禁用。"""


class ContentBlocked(RuntimeError):
    """内容安全拦截：跳过该资产，不跨后端重试。"""


class BackendUnavailable(RuntimeError):
    """限流/超时/服务错误：重试耗尽后冷却，池切下一家。"""


BLOCK_WORDS = ("敏感", "不安全", "违规", "审核", "内容安全", "data_inspection",
               "content_filter", "content_policy", "safety", "moderation", "risk_input")
FATAL_WORDS = ("invalid api key", "invalid_api_key", "unauthorized", "authentication",
               "insufficient", "余额", "欠费", "arrearage", "model not found",
               "does not exist", "no such model", "model_not_found")


@dataclass
class ProviderSpec:
    name: str
    base_url: str
    default_model: str
    key_env: str
    kind: str = "openai"          # openai | ollama | baidu_legacy
    image_style: str = "dataurl"  # dataurl | raw
    key_required: bool = True
    secret_env: str = ""
    note: str = ""
    vision: bool = True           # 默认模型是否支持图片输入；False=纯文本，仅可用于 chat
    category: str = "global"      # local | cn | cn-platform | global | global-platform | custom
    proxy: str = ""               # 该 provider 专属代理（自定义规格可配；内置为空）

# 配置页下拉框的分组显示名（顺序即展示顺序）
CATEGORY_LABELS: dict[str, str] = {
    "local": "本地服务",
    "cn": "国内官方",
    "cn-platform": "国内平台 / 算力",
    "global": "海外官方",
    "global-platform": "海外平台 / 推理",
    "custom": "自定义服务",
}


PROVIDERS: dict[str, ProviderSpec] = {
    # =============== 本地服务（category=local） ===============
    "ollama": ProviderSpec("ollama", "http://127.0.0.1:11434/v1", "qwen2.5vl:7b",
                           "OLLAMA_API_KEY", key_required=False, note="OpenAI 兼容",
                           category="local"),
    "ollama-native": ProviderSpec("ollama-native", "http://127.0.0.1:11434", "qwen2.5vl:7b",
                                  "OLLAMA_API_KEY", kind="ollama", key_required=False,
                                  category="local"),
    "llamacpp": ProviderSpec("llamacpp", "http://127.0.0.1:8080/v1", "local",
                             "LLAMACPP_API_KEY", key_required=False, note="需 --mmproj",
                             category="local"),
    "lmstudio": ProviderSpec("lmstudio", "http://127.0.0.1:1234/v1", "local",
                             "LMSTUDIO_API_KEY", key_required=False,
                             note="模型由 LM Studio 界面加载", category="local"),
    "vllm": ProviderSpec("vllm", "http://127.0.0.1:8001/v1", "Qwen/Qwen2.5-VL-7B-Instruct",
                         "VLLM_API_KEY", key_required=False, category="local"),

    # =============== 国内官方（category=cn） ===============
    "zhipu": ProviderSpec("zhipu", "https://open.bigmodel.cn/api/paas/v4", "glm-4v-flash",
                          "ZHIPU_API_KEY", image_style="raw", note="智谱 BigModel",
                          category="cn"),
    "zai": ProviderSpec("zai", "https://api.z.ai/api/paas/v4", "glm-4v-flash",
                        "ZAI_API_KEY", image_style="raw", category="cn",
                        note="Z.ai 国际站（与 paas/v4 同协议，base64 原串）；模型名以 --list-models 为准"),
    "dashscope": ProviderSpec("dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1",
                              "qwen-vl-plus", "DASHSCOPE_API_KEY", note="阿里百炼/千问",
                              category="cn"),
    "hunyuan": ProviderSpec("hunyuan", "https://api.hunyuan.cloud.tencent.com/v1",
                            "hunyuan-vision", "HUNYUAN_API_KEY", note="腾讯混元",
                            category="cn"),
    "qianfan": ProviderSpec("qianfan", "https://qianfan.baidubce.com/v2",
                            "ernie-4.5-turbo-vl-32k", "QIANFAN_API_KEY", note="百度千帆 v2",
                            category="cn"),
    "baidu-legacy": ProviderSpec("baidu-legacy", "https://aip.baidubce.com",
                                 "ernie-4.5-turbo-vl-32k", "BAIDU_API_KEY",
                                 kind="baidu_legacy", secret_env="BAIDU_SECRET_KEY",
                                 note="百度 v1 token 流，best-effort", category="cn"),
    "ark": ProviderSpec("ark", "https://ark.cn-beijing.volces.com/api/v3",
                        "doubao-1-5-vision-pro-32k-250115", "ARK_API_KEY",
                        note="火山方舟/豆包", category="cn"),
    "moonshot": ProviderSpec("moonshot", "https://api.moonshot.cn/v1",
                             "moonshot-v1-8k-vision-preview", "MOONSHOT_API_KEY",
                             note="月之暗面 Kimi", category="cn"),
    "stepfun": ProviderSpec("stepfun", "https://api.stepfun.com/v1",
                            "step-1o-vision-32k", "STEPFUN_API_KEY",
                            note="阶跃星辰", category="cn"),
    "yi": ProviderSpec("yi", "https://api.lingyiwanwu.com/v1", "yi-vision", "YI_API_KEY",
                       note="零一万物", category="cn"),
    "deepseek": ProviderSpec("deepseek", "https://api.deepseek.com", "deepseek-v4-flash",
                             "DEEPSEEK_API_KEY", vision=False, category="cn",
                             note="深度求索（纯文本：可用于 chat/改写/总结，不做图片标注）"),
    "minimax": ProviderSpec("minimax", "https://api.minimax.cn/v1", "MiniMax-M4",
                            "MINIMAX_API_KEY", category="cn",
                            note="MiniMax 原生多模态，OpenAI 兼容支持 image_url"),
    "spark": ProviderSpec("spark", "https://spark-api-open.xf-yun.com/v1", "4.0Ultra",
                          "SPARK_API_KEY", vision=False, category="cn",
                          note="讯飞星火（Bearer APIPassword，纯文本）"),
    "baichuan": ProviderSpec("baichuan", "https://api.baichuan-ai.com/v1", "Baichuan4-Turbo",
                             "BAICHUAN_API_KEY", vision=False, category="cn",
                             note="百川智能（纯文本，可用于 chat）；模型名以 --list-models / 控制台为准"),
    "360": ProviderSpec("360", "https://api.360.cn/v1", "360gpt2-pro",
                        "QIHU360_API_KEY", vision=False, category="cn",
                        note="360 智脑（纯文本，可用于 chat）；模型名以 --list-models / 控制台为准"),
    "xiaomi": ProviderSpec("xiaomi", "https://api.xiaomimimo.com/v1", "MiMo-VL-7B-RL",
                           "XIAOMI_API_KEY", category="cn",
                           note="小米 MiMo；模型名以 --list-models 为准"),
    "tokenhub": ProviderSpec("tokenhub", "https://tokenhub.tencentmaas.com/v1",
                             "hunyuan-turbos-vision", "TOKENHUB_API_KEY", category="cn",
                             note="腾讯云 TokenHub；模型名以 --list-models 为准"),

    # =============== 国内聚合 / 云算力平台（category=cn-platform） ===============
    # 平台模型列表会变：default_model 只是「开箱建议值」，实际请用配置页下拉或
    # --list-models 选中该平台当前上架的模型（/models 端点已自动适配）。
    "siliconflow": ProviderSpec("siliconflow", "https://api.siliconflow.cn/v1",
                                "Qwen/Qwen2.5-VL-72B-Instruct", "SILICONFLOW_API_KEY",
                                category="cn-platform", note="硅基流动 SiliconFlow"),
    "modelscope": ProviderSpec("modelscope", "https://api-inference.modelscope.cn/v1",
                               "Qwen/Qwen2.5-VL-72B-Instruct", "MODELSCOPE_API_KEY",
                               category="cn-platform", note="魔搭 ModelScope"),
    "gitee-ai": ProviderSpec("gitee-ai", "https://ai.gitee.com/v1",
                             "Qwen/Qwen2.5-VL-72B-Instruct", "GITEE_AI_API_KEY",
                             category="cn-platform", note="模力方舟 Gitee AI"),
    "infini-ai": ProviderSpec("infini-ai", "https://cloud.infini-ai.com/maas/v1",
                              "Qwen/Qwen2.5-VL-72B-Instruct", "INFINI_AI_API_KEY",
                              category="cn-platform", note="无问芯穹 Infini AI"),
    "ppio": ProviderSpec("ppio", "https://api.ppio.com/openai/v1",
                         "Qwen/Qwen2.5-VL-72B-Instruct", "PPIO_API_KEY",
                         category="cn-platform", note="派欧云 PPIO"),
    "huawei-maas": ProviderSpec("huawei-maas", "https://api.modelarts-maas.com/openai/v1",
                                "Qwen/Qwen2.5-VL-72B-Instruct", "HUAWEI_MAAS_API_KEY",
                                category="cn-platform", note="华为云 MaaS"),
    "ctyun": ProviderSpec("ctyun", "https://wishub-x6.ctyun.cn/v1",
                          "Qwen/Qwen2.5-VL-72B-Instruct", "CTYUN_API_KEY",
                          category="cn-platform", note="天翼云息壤"),
    "umodelverse": ProviderSpec("umodelverse", "https://api.modelverse.cn/v1",
                                "Qwen/Qwen2.5-VL-72B-Instruct", "UMODELVERSE_API_KEY",
                                category="cn-platform", note="优刻得 UModelVerse"),
    "edgefn": ProviderSpec("edgefn", "https://api.edgefn.net/v1",
                           "Qwen/Qwen2.5-VL-72B-Instruct", "EDGEFN_API_KEY",
                           category="cn-platform", note="白山智算"),

    # =============== 海外官方（category=global） ===============
    "openai": ProviderSpec("openai", "https://api.openai.com/v1", "gpt-4o-mini",
                           "OPENAI_API_KEY", category="global"),
    "gemini": ProviderSpec("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                           "gemini-2.0-flash", "GEMINI_API_KEY", category="global",
                           note="Google Gemini OpenAI 兼容层（beta）"),
    "anthropic": ProviderSpec("anthropic", "https://api.anthropic.com/v1", "claude-opus-5-6",
                              "ANTHROPIC_API_KEY", category="global",
                              note="Claude OpenAI SDK 兼容层（不支持 Responses API）"),
    "xai": ProviderSpec("xai", "https://api.x.ai/v1", "grok-2-vision-latest",
                        "XAI_API_KEY", category="global", note="xAI Grok 视觉"),
    "mistral": ProviderSpec("mistral", "https://api.mistral.ai/v1", "pixtral-large-latest",
                            "MISTRAL_API_KEY", category="global",
                            note="Pixtral 已标记 deprecated，建议 --list-models 选当前视觉模型"),

    # =============== 海外聚合 / 推理平台（category=global-platform） ===============
    "openrouter": ProviderSpec("openrouter", "https://openrouter.ai/api/v1",
                               "qwen/qwen2.5-vl-72b-instruct", "OPENROUTER_API_KEY",
                               category="global-platform"),
    "groq": ProviderSpec("groq", "https://api.groq.com/openai/v1",
                         "meta-llama/llama-4-scout-17b-16e-instruct", "GROQ_API_KEY",
                         category="global-platform",
                         note="模型名以 --list-models 为准；部分可选参数被拒（如 logprobs）"),
    "together": ProviderSpec("together", "https://api.together.ai/v1",
                             "Qwen/Qwen2.5-VL-72B-Instruct", "TOGETHER_API_KEY",
                             category="global-platform", note="Together AI"),
    "fireworks": ProviderSpec("fireworks", "https://api.fireworks.ai/inference/v1",
                              "accounts/fireworks/models/kimi-k2p5", "FIREWORKS_API_KEY",
                              category="global-platform",
                              note="模型 ID 形如 accounts/fireworks/models/…"),
    "deepinfra": ProviderSpec("deepinfra", "https://api.deepinfra.com/v1/openai",
                              "Qwen/Qwen2.5-VL-72B-Instruct", "DEEPINFRA_API_KEY",
                              category="global-platform"),
    "novita": ProviderSpec("novita", "https://api.novita.ai/v3/openai",
                           "Qwen/Qwen2.5-VL-72B-Instruct", "NOVITA_API_KEY",
                           category="global-platform", note="Novita AI"),
    "nvidia-nim": ProviderSpec("nvidia-nim", "https://integrate.api.nvidia.com/v1",
                               "meta/llama-3.2-11b-vision-instruct", "NVIDIA_API_KEY",
                               category="global-platform", note="NVIDIA NIM 托管端点"),
    "huggingface": ProviderSpec("huggingface", "https://router.huggingface.co/v1",
                                "Qwen/Qwen2.5-VL-72B-Instruct", "HF_TOKEN",
                                category="global-platform",
                                note="HF Inference Providers；模型名可带 :provider 后缀"),
    "cerebras": ProviderSpec("cerebras", "https://api.cerebras.ai/v1", "kimi-k3",
                             "CEREBRAS_API_KEY", category="global-platform",
                             note="图片最大 10MiB/请求；模型名以 --list-models 为准"),
}

# 内置 provider 名（模块加载时冻结）：自定义规格不得覆盖，避免默认 ollama 等被静默改掉
BUILTIN_PROVIDERS = frozenset(PROVIDERS)

PROMPT = (
    "请描述这张图片的内容，并给出 6-12 个中文标签，判断是否含马赛克。"
    "以 JSON 返回：{\"description\": \"...\", \"tags\": [...], \"has_mosaic\": false}\n"
    "只输出 JSON 本身，不要输出代码块标记或任何额外说明。"
    "标签用可检索的场景/构图/视觉属性词，不要用人名。"
)

# 可选受控词表：由 scripts/annotate_vlm.py --tag-vocab 注入。
# 默认不传 → PROMPT 与历史版本逐字一致；传了才在末尾追加一段「优先复用」提示，
# 让新数据集的标签向库内既有词表收敛，减少同义词泛滥。
TAG_VOCAB_MAX = 120
TAG_VOCAB_MAX_CHARS = 1200


def with_tag_vocab(prompt: str, vocab: list[str] | None) -> str:
    if not vocab:
        return prompt
    words, used = [], 0
    for w in vocab:
        s = str(w).strip()
        if not s or "\n" in s or "\r" in s or len(s) > 64:
            continue
        if used + len(s) + 1 > TAG_VOCAB_MAX_CHARS:
            break
        words.append(s)
        used += len(s) + 1
        if len(words) >= TAG_VOCAB_MAX:
            break
    if not words:
        return prompt
    return (prompt + "\n库内已有标签词表，请优先从中选用语义相符的词（原样使用，"
            "不要造同义词）；确有新概念再补充新标签：\n"
            + "、".join(words) + "。")


class HttpVlmBackend:
    """单个后端。线程安全：last_* 用 thread-local，限流用锁。"""

    def __init__(self, spec: ProviderSpec, model: str | None = None,
                 api_key: str | None = None, base_url: str | None = None, *,
                 max_side=1024, jpeg_quality=85, max_tokens=512, temperature=0.01,
                 timeout=120.0, max_retries=3, rpm=0.0, http: httpx.Client | None = None,
                 proxy: str | None = None, tag_vocabulary: list[str] | None = None):
        self.spec = spec
        self.name = spec.name
        self.model = model or spec.default_model
        self.base_url = (base_url or spec.base_url).rstrip("/")
        self.api_key = api_key or os.getenv(spec.key_env) or ""
        self.secret = os.getenv(spec.secret_env) if spec.secret_env else ""
        if spec.key_required and not self.api_key:
            raise BackendFatal(f"{spec.name}: 缺少 {spec.key_env}")
        if spec.kind == "baidu_legacy" and not (self.api_key and self.secret):
            raise BackendFatal("baidu-legacy 需要 BAIDU_API_KEY + BAIDU_SECRET_KEY")
        self.max_side, self.jpeg_quality = max_side, jpeg_quality
        self.max_tokens, self.temperature = max_tokens, temperature
        self.max_retries = max_retries
        self.min_interval = 60.0 / rpm if rpm > 0 else 0.0
        # trust_env=False：代理决策统一由 proxy_support 接管，避免环境变量二次劫持
        self._http = http or httpx.Client(timeout=timeout, **ps.client_kwargs(proxy))
        self.proxy = ps.normalize_proxy(proxy)
        self._image_style = spec.image_style
        self.tag_vocabulary = [str(x) for x in (tag_vocabulary or [])]
        self.prompt = with_tag_vocab(PROMPT, self.tag_vocabulary)
        self._gate = threading.Lock()
        self._next_slot = 0.0
        self._token = None
        self._token_exp = 0.0
        self._local = threading.local()

    # ---- 供批量脚本记录，不属于端口契约 ----
    @property
    def last_raw(self):
        return getattr(self._local, "raw", "")

    @property
    def last_usage(self):
        return getattr(self._local, "usage", {})

    @property
    def label(self):
        return f"{self.name}/{self.model}"

    def _throttle(self):
        if self.min_interval <= 0:
            return
        with self._gate:
            now = time.perf_counter()
            wait = max(0.0, self._next_slot - now)
            self._next_slot = max(now, self._next_slot) + self.min_interval
        if wait:
            time.sleep(wait)

    def _encode(self, image_bytes: bytes) -> str:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail((self.max_side, self.max_side))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.jpeg_quality)
        return base64.b64encode(buf.getvalue()).decode()

    def _baidu_token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = self._http.post("https://aip.baidubce.com/oauth/2.0/token",
                            params={"grant_type": "client_credentials",
                                    "client_id": self.api_key, "client_secret": self.secret})
        d = r.json()
        if "access_token" not in d:
            raise BackendFatal(f"baidu token 失败: {str(d)[:200]}")
        self._token = d["access_token"]
        self._token_exp = time.time() + float(d.get("expires_in", 2592000))
        return self._token

    def _request(self, b64: str) -> dict:
        style = self._image_style
        url = b64 if style == "raw" else f"data:image/jpeg;base64,{b64}"
        content = [{"type": "text", "text": self.prompt}]
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        if self.spec.kind == "ollama":
            endpoint = f"{self.base_url}/api/chat"
            payload = {"model": self.model, "stream": False,
                       "messages": [{"role": "user", "content": self.prompt, "images": [b64]}],
                       "options": {"temperature": self.temperature, "num_predict": self.max_tokens}}
        elif self.spec.kind == "baidu_legacy":
            endpoint = (f"{self.base_url}/rpc/2.0/ai_custom/v1/wenxinworkshop/chat/"
                        f"{self.model}?access_token={self._baidu_token()}")
            payload = {"messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": self.prompt}]}],
                "temperature": self.temperature, "max_output_tokens": self.max_tokens}
        else:
            endpoint = f"{self.base_url}/chat/completions"
            payload = {"model": self.model, "stream": False,
                       "temperature": self.temperature, "max_tokens": self.max_tokens,
                       "messages": [{"role": "user", "content": [
                           {"type": "image_url", "image_url": {"url": url}},
                           {"type": "text", "text": self.prompt}]}]}

        delay, last = 1.0, ""
        for _ in range(self.max_retries):
            self._throttle()
            try:
                r = self._http.post(endpoint, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = f"{type(e).__name__}: {e}"
                time.sleep(delay + random.random())
                delay = min(delay * 2, 20)
                continue

            if r.status_code == 200:
                return r.json()

            body = r.text
            low = body.lower()
            last = f"HTTP {r.status_code} {body[:220]}"
            if any(w in low for w in BLOCK_WORDS):
                raise ContentBlocked(last)
            if r.status_code in (401, 403) or any(w in low for w in FATAL_WORDS):
                raise BackendFatal(last)
            if r.status_code == 400 and self._image_style == "raw":
                self._image_style = "dataurl"      # 自愈：换编码形式重投
                raise _Retry("image style switched")
            if r.status_code == 429 or r.status_code >= 500:
                ra = r.headers.get("Retry-After")
                time.sleep(float(ra) if ra and ra.replace(".", "").isdigit() else delay + random.random())
                delay = min(delay * 2, 20)
                continue
            raise BackendUnavailable(last)
        raise BackendUnavailable(f"重试耗尽: {last}")

    @staticmethod
    def _content(data: dict) -> str:
        if "message" in data and isinstance(data["message"], dict):   # ollama native
            c = data["message"].get("content") or ""
        else:
            ch = (data.get("choices") or [{}])[0]
            c = (ch.get("message") or {}).get("content") or ch.get("text") or ""
        if isinstance(c, list):
            c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
        return c

    def caption(self, image_bytes: bytes) -> VlmResult:
        if not self.spec.vision:
            raise BackendFatal(f"{self.name} 是纯文本 LLM，不支持图片标注；"
                               f"请用于智能搜索/chat，或换视觉模型")
        b64 = self._encode(image_bytes)
        for attempt in range(2):
            try:
                data = self._request(b64)
                break
            except _Retry:
                if attempt == 1:
                    raise BackendUnavailable("image style 切换后仍失败")
                continue
        content = self._content(data)
        self._local.raw = content
        self._local.usage = data.get("usage") or {}
        return parse_result(content)

    # ---------------- 单次请求多图（batch 推理，可选开启） ----------------
    def _request_batch(self, b64_list: list[str]) -> dict:
        """把 N 张图放进一次请求，要求模型返回长度=N 的 JSON 数组。

        与 _request 用同一套鉴权/限流/重试/错误分类，只是 payload 与 prompt 不同；
        任何不支持该形式的服务都会走异常 → 上层自动降级逐张推理，不影响既有结果。
        """
        n = len(b64_list)
        prompt = (f"下面按顺序给出 {n} 张图片。请逐张描述内容并给出 6-12 个中文标签、"
                  f"判断是否含马赛克。以 JSON 数组返回，数组必须恰好 {n} 个元素，"
                  '每个元素形如 {"description": "...", "tags": [...], "has_mosaic": false}。'
                  "只输出 JSON 数组本身，不要代码块或额外说明。")
        prompt = with_tag_vocab(prompt, self.tag_vocabulary)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        urls = [f"data:image/jpeg;base64,{b}" for b in b64_list]
        if self.spec.kind == "ollama":
            endpoint = f"{self.base_url}/api/chat"
            payload = {"model": self.model, "stream": False,
                       "messages": [{"role": "user", "content": prompt,
                                     "images": b64_list}],
                       "options": {"temperature": self.temperature,
                                   "num_predict": max(self.max_tokens, 256 * n)}}
        else:
            endpoint = f"{self.base_url}/chat/completions"
            content = [{"type": "text", "text": prompt}] + [
                {"type": "image_url", "image_url": {"url": u}} for u in urls]
            payload = {"model": self.model, "stream": False,
                       "temperature": self.temperature,
                       "max_tokens": max(self.max_tokens, 256 * n),
                       "messages": [{"role": "user", "content": content}]}
        delay, last = 1.0, ""
        for _ in range(self.max_retries):
            self._throttle()
            try:
                r = self._http.post(endpoint, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = f"{type(e).__name__}: {e}"
                time.sleep(delay + random.random())
                delay = min(delay * 2, 20)
                continue
            if r.status_code == 200:
                return r.json()
            body, low = r.text, r.text.lower()
            last = f"HTTP {r.status_code} {body[:220]}"
            if any(w in low for w in BLOCK_WORDS):
                raise ContentBlocked(last)
            if r.status_code in (401, 403) or any(w in low for w in FATAL_WORDS):
                raise BackendFatal(last)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(delay + random.random())
                delay = min(delay * 2, 20)
                continue
            raise BackendUnavailable(last)
        raise BackendUnavailable(f"批量重试耗尽: {last}")

    @staticmethod
    def _parse_batch(content: str, n: int) -> list[VlmResult]:
        text = strip_fence(content)
        arr = None
        lo, hi = text.find("["), text.rfind("]")
        if lo >= 0 and hi > lo:
            try:
                arr = json.loads(text[lo:hi + 1])
            except (json.JSONDecodeError, ValueError):
                arr = None
        if not isinstance(arr, list):
            raise BackendUnavailable("批量响应不是 JSON 数组")
        elems = [e for e in arr if isinstance(e, dict)]
        if len(elems) != n:
            raise BackendUnavailable(f"批量响应元素数 {len(elems)} != {n}")
        return [parse_result(json.dumps(e, ensure_ascii=False)) for e in elems]

    def caption_batch(self, image_list: list[bytes]) -> list[VlmResult]:
        """N 张图一次请求；失败抛 BackendUnavailable/ContentBlocked，由池或脚本降级逐张。"""
        if not self.spec.vision:
            raise BackendFatal(f"{self.name} 是纯文本 LLM，不支持图片标注")
        if not image_list:
            return []
        b64_list = [self._encode(b) for b in image_list]
        data = self._request_batch(b64_list)
        content = self._content(data)
        self._local.raw = content
        self._local.usage = data.get("usage") or {}
        return self._parse_batch(content, len(image_list))

    # ==== 追加到 HttpVlmBackend 类内部 ====
    def chat(self, prompt: str, system_prompt: str = "You are a helpful assistant.") -> str:
        """纯文本对话端口（用于意图识别、查询改写、RAG 总结）。"""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        if self.spec.kind == "ollama":
            endpoint = f"{self.base_url}/api/chat"
            payload = {
                "model": self.model, "stream": False,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt}
                ],
                "options": {"temperature": 0.1, "num_predict": 1024}
            }
        elif self.spec.kind == "baidu_legacy":
            # 百度 v1 纯文本接口 (简化处理，若不用百度可忽略)
            endpoint = (f"{self.base_url}/rpc/2.0/ai_custom/v1/wenxinworkshop/chat/"
                        f"{self.model}?access_token={self._baidu_token()}")
            payload = {"messages": [{"role": "user", "content": prompt}]}
        else:
            endpoint = f"{self.base_url}/chat/completions"
            payload = {
                "model": self.model, "stream": False,
                "temperature": 0.1, "max_tokens": 1024,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt}
                ]
            }

        self._throttle()
        try:
            r = self._http.post(endpoint, json=payload, headers=headers, timeout=60.0)
            if r.status_code != 200:
                raise BackendUnavailable(f"chat HTTP {r.status_code}: {r.text[:100]}")
            data = r.json()
            return self._content(data).strip()
        except Exception as e:
            raise BackendUnavailable(f"chat failed: {e}")


class _Retry(Exception):
    pass


class VlmPool:
    """多后端池：轮询 + 故障转移 + 冷却熔断。caption 端口与单后端一致。"""

    def __init__(self, backends: list[HttpVlmBackend], cooldown: float = 60.0):
        if not backends:
            raise BackendFatal("没有可用后端")
        self.backends = backends
        self.cooldown = cooldown
        self._i = 0
        self._lock = threading.Lock()
        self._cool: dict[str, float] = {}
        self._dead: set[str] = set()
        self.stats: dict[str, dict] = {b.label: {"ok": 0, "blocked": 0, "fail": 0} for b in backends}
        self._local = threading.local()

    @property
    def last_backend(self):
        return getattr(self._local, "backend", "")

    @property
    def last_raw(self):
        return getattr(self._local, "raw", "")

    @property
    def last_usage(self):
        return getattr(self._local, "usage", {})

    def _order(self):
        with self._lock:
            now = time.perf_counter()
            alive = [b for b in self.backends
                     if b.label not in self._dead and self._cool.get(b.label, 0) <= now]
            if not alive:
                self._cool.clear()
                alive = [b for b in self.backends if b.label not in self._dead]
            if not alive:
                raise BackendFatal("所有后端均已禁用（鉴权/余额/模型名问题）")
            start = self._i % len(alive)
            self._i += 1
            return alive[start:] + alive[:start]

    def caption(self, image_bytes: bytes) -> VlmResult:
        errs = []
        for b in self._order():
            try:
                r = b.caption(image_bytes)
            except ContentBlocked:
                with self._lock:
                    self.stats[b.label]["blocked"] += 1
                raise                                    # 不跨后端重试
            except BackendFatal as e:
                with self._lock:
                    self._dead.add(b.label)
                    self.stats[b.label]["fail"] += 1
                errs.append(f"{b.label} FATAL {e}")
                continue
            except Exception as e:
                with self._lock:
                    self._cool[b.label] = time.perf_counter() + self.cooldown
                    self.stats[b.label]["fail"] += 1
                errs.append(f"{b.label} {type(e).__name__}: {str(e)[:120]}")
                continue
            with self._lock:
                self.stats[b.label]["ok"] += 1
            self._local.backend = b.label
            self._local.raw = b.last_raw
            self._local.usage = b.last_usage
            return r
        raise BackendUnavailable(" | ".join(errs) or "无可用后端")

    def caption_batch(self, image_list: list[bytes]) -> list[VlmResult]:
        """多图单请求版 caption：与 caption 同款轮询/熔断；失败切下一家或抛出由脚本降级。"""
        errs = []
        for b in self._order():
            try:
                rs = b.caption_batch(image_list)
            except ContentBlocked:
                with self._lock:
                    self.stats[b.label]["blocked"] += 1
                raise
            except BackendFatal as e:
                with self._lock:
                    self._dead.add(b.label)
                    self.stats[b.label]["fail"] += 1
                errs.append(f"{b.label} FATAL {e}")
                continue
            except Exception as e:
                with self._lock:
                    self._cool[b.label] = time.perf_counter() + self.cooldown
                    self.stats[b.label]["fail"] += 1
                errs.append(f"{b.label} {type(e).__name__}: {str(e)[:120]}")
                continue
            with self._lock:
                self.stats[b.label]["ok"] += 1
            self._local.backend = b.label
            self._local.raw = b.last_raw
            self._local.usage = b.last_usage
            return rs
        raise BackendUnavailable(" | ".join(errs) or "无可用后端（批量）")

    # ==== 追加到 VlmPool 类内部 ====
    def chat(self, prompt: str, system_prompt: str = "You are a helpful assistant.") -> str:
        errs = []
        for b in self._order():
            try:
                return b.chat(prompt, system_prompt)
            except Exception as e:
                errs.append(f"{b.label}: {e}")
                continue
        raise BackendUnavailable(" | ".join(errs) or "无可用后端进行 chat")
        

def register_provider_specs(specs: dict | None) -> list[str]:
    """把自定义 provider 规格注册进 PROVIDERS（Web 配置页 / CLI --provider-config 共用）。

    specs 形如 {"my-llm": {"base_url": "...", "default_model": "...",
                           "kind": "openai"|"ollama", "key_env": "...",
                           "api_key": "...", "image_style": "dataurl"|"raw", "note": "..."}}
    只影响新增/覆盖的 key；内置规格不会被删除。api_key 直接注入 os.environ[key_env]
    （仅当前进程，不落盘），这样 HttpVlmBackend 的既有读取逻辑一字不用改。
    """
    out = []
    for name, cfg in (specs or {}).items():
        name = str(name).strip()
        if not name or not isinstance(cfg, dict):
            continue
        if name in BUILTIN_PROVIDERS:
            continue          # 内置规格只读，自定义配置不能覆盖它们
        key_env = str(cfg.get("key_env") or f"{name.upper().replace('-', '_')}_API_KEY")
        api_key = str(cfg.get("api_key") or "")
        if api_key and not os.getenv(key_env):
            os.environ[key_env] = api_key
        PROVIDERS[name] = ProviderSpec(
            name=name,
            base_url=str(cfg.get("base_url") or "http://127.0.0.1:11434/v1"),
            default_model=str(cfg.get("default_model") or cfg.get("model") or "local"),
            key_env=key_env,
            kind=str(cfg.get("kind") or "openai"),
            image_style=str(cfg.get("image_style") or "dataurl"),
            key_required=bool(cfg.get("key_required", bool(api_key) or bool(os.getenv(key_env)))),
            secret_env=str(cfg.get("secret_env") or ""),
            note=str(cfg.get("note") or "自定义服务"),
            vision=bool(cfg.get("vision", True)),
            category=str(cfg.get("category") or "custom"),
            proxy=ps.normalize_proxy(cfg.get("proxy") or ""),
        )
        out.append(name)
    return out


def list_provider_specs() -> dict:
    """给 Web 配置页用的脱敏规格清单（绝不返回 api_key 值）。"""
    return {name: {"name": p.name, "base_url": p.base_url,
                   "default_model": p.default_model, "kind": p.kind,
                   "image_style": p.image_style, "key_env": p.key_env,
                   "key_required": p.key_required, "note": p.note,
                   "vision": p.vision, "category": p.category,
                   "category_label": CATEGORY_LABELS.get(p.category, p.category),
                   "local": p.category == "local",
                   "proxy": ps.mask_proxy(p.proxy), "has_proxy": bool(p.proxy),
                   "has_key": bool(os.getenv(p.key_env))}
            for name, p in PROVIDERS.items()}


def list_service_models(name: str, *, base_url: str | None = None,
                        api_key: str | None = None, timeout: float = 5.0,
                        proxy: str | None = None) -> dict:
    """列举某个服务上实际可用的模型（供模型下拉框 / --list-models）。

    ollama native → /api/tags；OpenAI 兼容（含 ollama /v1、llama.cpp、云端）→ /models；
    llama.cpp 额外读 /props 拿当前加载的模型。失败只返回 error，不抛异常。
    """
    spec = PROVIDERS.get(name)
    if spec is None:
        return {"models": [], "error": f"未知 provider: {name}"}
    base = (base_url or spec.base_url).rstrip("/")
    key = api_key or os.getenv(spec.key_env) or ""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    out: dict = {"provider": name, "base_url": base, "models": [], "loaded_model": None}
    try:
        if spec.kind == "ollama" or name == "ollama-native":
            endpoints = [f"{base}/api/tags"]
        elif name == "ollama" and base.endswith("/v1"):
            endpoints = [f"{base[:-3]}/api/tags"]        # OpenAI 兼容端口也能查原生 tags
        else:
            # 聚合平台端点形态各异（…/v1、…/v4、…/v1/openai、…/v3/openai、无版本后缀），
            # 一律先试 base + /models；无版本后缀的再补 /v1/models。
            endpoints = [f"{base}/models"]
            if not base.endswith(("/v1", "/v2", "/v3", "/v4")):
                endpoints.append(f"{base}/v1/models")
        data = None
        for ep in endpoints:
            try:
                r = httpx.get(ep, headers=headers, timeout=timeout,
                              **ps.client_kwargs(proxy))
                if r.status_code == 200:
                    data = r.json(); out["endpoint"] = ep; break
            except Exception:
                continue
        if data is None:
            out["error"] = "服务未响应（未启动 / 地址不对 / 需要 API Key）"
        elif spec.kind == "ollama" or (name == "ollama" and "/api/tags" in str(out.get("endpoint"))):
            out["models"] = sorted({str(m.get("name") or m.get("model") or "")
                                    for m in (data.get("models") or []) if isinstance(m, dict)} - {""})
        else:
            out["models"] = sorted({str(m.get("id") or "") for m in (data.get("data") or [])
                                    if isinstance(m, dict)} - {""})
        if name in ("llamacpp", "llamacpp-native"):
            try:
                pr = httpx.get(f"{base.rstrip('/').removesuffix('/v1')}/props",
                               headers=headers, timeout=timeout,
                               **ps.client_kwargs(proxy))
                if pr.status_code == 200:
                    d = pr.json()
                    out["loaded_model"] = (d.get("default_generation_settings") or {}).get("model") \
                                          or d.get("model")
                    if out["loaded_model"] and out["loaded_model"] not in out["models"]:
                        out["models"] = sorted(set(out["models"]) | {out["loaded_model"]})
            except Exception:
                pass
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def build_pool(providers: list[str], models: dict | None = None,
               base_urls: dict | None = None, *, rpm: dict | None = None,
               concurrency_hint: int = 3, api_keys: dict | None = None,
               provider_specs: dict | None = None,
               proxy: str | None = None, proxies: dict | None = None,
               no_proxy: str | None = None, **kw) -> VlmPool:
    # 新参数全部可选：不传时与改造前逐字等价
    if provider_specs:
        register_provider_specs(provider_specs)
    models, base_urls, rpm, api_keys = (models or {}, base_urls or {},
                                        rpm or {}, api_keys or {})
    timeout = kw.pop("timeout", 120.0)
    limits = httpx.Limits(max_connections=max(8, concurrency_hint * 4))

    # 先为每个 provider 解析代理；相同代理串共享一个 httpx.Client（连接池复用），
    # 不同代理串各自建 client，避免「云端走代理、本地 ollama 也被代理」互相串味。
    resolved: dict[str, str] = {}
    for name in providers:
        spec = PROVIDERS.get(name)
        base = (base_urls.get(name) or (spec.base_url if spec else ""))
        resolved[name] = ps.resolve_proxy(
            name, base, proxy=proxy, proxies=proxies, no_proxy=no_proxy,
            spec_proxy=getattr(spec, "proxy", ""))[0]
    clients: dict[str, httpx.Client] = {}
    def client_for(p: str) -> httpx.Client:
        if p not in clients:
            clients[p] = httpx.Client(timeout=timeout, limits=limits,
                                      **ps.client_kwargs(p))
        return clients[p]

    backends, skipped = [], []
    for name in providers:
        spec = PROVIDERS.get(name)
        if spec is None:
            skipped.append(f"{name}: 未知 provider")
            continue
        try:
            backends.append(HttpVlmBackend(
                spec, model=models.get(name), base_url=base_urls.get(name),
                api_key=api_keys.get(name), rpm=rpm.get(name, 0.0),
                http=client_for(resolved[name]), proxy=resolved[name], **kw))
        except BackendFatal as e:
            skipped.append(str(e))
        except Exception as e:      # 例如 socks5 缺 httpx[socks]：可读跳过，不炸整池
            skipped.append(f"{name}: 代理/客户端构造失败 {type(e).__name__}: {str(e)[:160]}")
    for s in skipped:
        print(f"  [skip] {s}")
    return VlmPool(backends)