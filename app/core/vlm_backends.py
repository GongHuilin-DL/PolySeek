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


PROVIDERS: dict[str, ProviderSpec] = {
    # 本地
    "ollama": ProviderSpec("ollama", "http://127.0.0.1:11434/v1", "qwen2.5vl:7b",
                           "OLLAMA_API_KEY", key_required=False, note="OpenAI 兼容"),
    "ollama-native": ProviderSpec("ollama-native", "http://127.0.0.1:11434", "qwen2.5vl:7b",
                                  "OLLAMA_API_KEY", kind="ollama", key_required=False),
    "llamacpp": ProviderSpec("llamacpp", "http://127.0.0.1:8080/v1", "local",
                             "LLAMACPP_API_KEY", key_required=False, note="需 --mmproj"),
    "lmstudio": ProviderSpec("lmstudio", "http://127.0.0.1:1234/v1", "local",
                             "LMSTUDIO_API_KEY", key_required=False),
    "vllm": ProviderSpec("vllm", "http://127.0.0.1:8001/v1", "Qwen/Qwen2.5-VL-7B-Instruct",
                         "VLLM_API_KEY", key_required=False),
    # 云端
    "zhipu": ProviderSpec("zhipu", "https://open.bigmodel.cn/api/paas/v4", "glm-4v-flash",
                          "ZHIPU_API_KEY", image_style="raw"),
    "dashscope": ProviderSpec("dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1",
                              "qwen-vl-plus", "DASHSCOPE_API_KEY", note="阿里百炼/千问"),
    "hunyuan": ProviderSpec("hunyuan", "https://api.hunyuan.cloud.tencent.com/v1",
                            "hunyuan-vision", "HUNYUAN_API_KEY", note="腾讯"),
    "qianfan": ProviderSpec("qianfan", "https://qianfan.baidubce.com/v2",
                            "ernie-4.5-turbo-vl-32k", "QIANFAN_API_KEY", note="百度 v2"),
    "baidu-legacy": ProviderSpec("baidu-legacy", "https://aip.baidubce.com",
                                 "ernie-4.5-turbo-vl-32k", "BAIDU_API_KEY",
                                 kind="baidu_legacy", secret_env="BAIDU_SECRET_KEY",
                                 note="v1 token 流，best-effort"),
    "ark": ProviderSpec("ark", "https://ark.cn-beijing.volces.com/api/v3",
                        "doubao-1-5-vision-pro-32k-250115", "ARK_API_KEY", note="火山豆包"),
    "siliconflow": ProviderSpec("siliconflow", "https://api.siliconflow.cn/v1",
                                "Qwen/Qwen2.5-VL-72B-Instruct", "SILICONFLOW_API_KEY"),
    "openrouter": ProviderSpec("openrouter", "https://openrouter.ai/api/v1",
                               "qwen/qwen2.5-vl-72b-instruct", "OPENROUTER_API_KEY"),
    "moonshot": ProviderSpec("moonshot", "https://api.moonshot.cn/v1",
                             "moonshot-v1-8k-vision-preview", "MOONSHOT_API_KEY"),
    "stepfun": ProviderSpec("stepfun", "https://api.stepfun.com/v1",
                            "step-1o-vision-32k", "STEPFUN_API_KEY"),
    "yi": ProviderSpec("yi", "https://api.lingyiwanwu.com/v1", "yi-vision", "YI_API_KEY"),
    "openai": ProviderSpec("openai", "https://api.openai.com/v1", "gpt-4o-mini", "OPENAI_API_KEY"),
    "gemini": ProviderSpec("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                           "gemini-2.0-flash", "GEMINI_API_KEY"),
}

PROMPT = (
    "请描述这张图片的内容，并给出 6-12 个中文标签，判断是否含马赛克。"
    "以 JSON 返回：{\"description\": \"...\", \"tags\": [...], \"has_mosaic\": false}\n"
    "只输出 JSON 本身，不要输出代码块标记或任何额外说明。"
    "标签用可检索的场景/构图/视觉属性词，不要用人名。"
)


class HttpVlmBackend:
    """单个后端。线程安全：last_* 用 thread-local，限流用锁。"""

    def __init__(self, spec: ProviderSpec, model: str | None = None,
                 api_key: str | None = None, base_url: str | None = None, *,
                 max_side=1024, jpeg_quality=85, max_tokens=512, temperature=0.01,
                 timeout=120.0, max_retries=3, rpm=0.0, http: httpx.Client | None = None):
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
        self._http = http or httpx.Client(timeout=timeout)
        self._image_style = spec.image_style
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
        content = [{"type": "text", "text": PROMPT}]
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        if self.spec.kind == "ollama":
            endpoint = f"{self.base_url}/api/chat"
            payload = {"model": self.model, "stream": False,
                       "messages": [{"role": "user", "content": PROMPT, "images": [b64]}],
                       "options": {"temperature": self.temperature, "num_predict": self.max_tokens}}
        elif self.spec.kind == "baidu_legacy":
            endpoint = (f"{self.base_url}/rpc/2.0/ai_custom/v1/wenxinworkshop/chat/"
                        f"{self.model}?access_token={self._baidu_token()}")
            payload = {"messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": PROMPT}]}],
                "temperature": self.temperature, "max_output_tokens": self.max_tokens}
        else:
            endpoint = f"{self.base_url}/chat/completions"
            payload = {"model": self.model, "stream": False,
                       "temperature": self.temperature, "max_tokens": self.max_tokens,
                       "messages": [{"role": "user", "content": [
                           {"type": "image_url", "image_url": {"url": url}},
                           {"type": "text", "text": PROMPT}]}]}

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
        

def build_pool(providers: list[str], models: dict | None = None,
               base_urls: dict | None = None, *, rpm: dict | None = None,
               concurrency_hint: int = 3, **kw) -> VlmPool:
    models, base_urls, rpm = models or {}, base_urls or {}, rpm or {}
    http = httpx.Client(timeout=kw.pop("timeout", 120.0),
                        limits=httpx.Limits(max_connections=max(8, concurrency_hint * 4)))
    backends, skipped = [], []
    for name in providers:
        spec = PROVIDERS.get(name)
        if spec is None:
            skipped.append(f"{name}: 未知 provider")
            continue
        try:
            backends.append(HttpVlmBackend(
                spec, model=models.get(name), base_url=base_urls.get(name),
                rpm=rpm.get(name, 0.0), http=http, **kw))
        except BackendFatal as e:
            skipped.append(str(e))
    for s in skipped:
        print(f"  [skip] {s}")
    return VlmPool(backends)