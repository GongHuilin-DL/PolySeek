# PolySeek

**Local-first multimodal media retrieval for images and videos.**

[简体中文](README.zh-CN.md) · [License](LICENSE)

PolySeek indexes your own media library and lets you search it four ways at once —
structured tags, text semantics, visual similarity, and face identity — then fuses the
results with weighted Reciprocal Rank Fusion. Everything runs on your machine: your
files, your database, your models.

---

## Why

Most photo search tools give you one signal (usually CLIP similarity) and one ranking.
Real queries are messier: *"the person from that conference talk, in a red jacket,
sometime last winter."* That needs face identity **and** semantics **and** metadata
filters, combined in a way you can measure and tune.

PolySeek is built around three commitments:

1. **Ports & adapters** — swap SigLIP for another embedder, InsightFace for another
   face model, or Ollama for a cloud VLM, without touching retrieval orchestration.
2. **Measurable quality** — a TREC-style evaluation harness (pooled candidates, human
   relevance judgments, nDCG / Recall / MRR / bpref) ships with the project.
3. **Single machine first, scale out later** — the same codebase runs standalone or as
   a federated gateway over independent nodes.

---

## Features

**Retrieval**
- Four parallel channels: `filter` (T-s), `semantic` (T-c), `visual` (V), `face` (F)
- Weighted RRF fusion (`rrf_k` default 60, aligned with Elasticsearch / Milvus)
- Scene-level video folding — one video won't flood your top-10 with adjacent frames
- Per-asset segment cap (field-collapse semantics)
- Face granularity switch: per-face or per-asset
- Progressive SSE streaming (`/api/search/stream`)

**Ingestion & annotation**
- Idempotent unified image/video ingest (SHA-256 + perceptual hash, symlink-aware)
- PySceneDetect shot boundaries + sampled frame embedding
- Watchdog directory monitoring with debounce → incremental ingest
- Multi-provider VLM pool (Ollama / llama.cpp / LM Studio / vLLM + 12 cloud APIs)
  with failover, rate limiting, content-block handling, resumable cache
- Two-stage annotation: AI proposes → human approves → SQLite triggers flip
  `is_searchable` → projection syncs to LanceDB

**Identity & cognition**
- DBSCAN face clustering, visual merge / split of identities
- LLM intent routing: query rewriting, tag extraction, dynamic channel weights
- Optional RAG summary over retrieved results
- Data-driven tag mining (`mine_visual_tags.py`) — measures which tags are actually
  retrievable by *your* model on *your* library, instead of hand-written word lists

**Operations**
- Admin panel: search, assets, annotation review, face identities, reconciliation
  (7 themes + custom color, light/dark, server-side pagination, lightbox with
  zoom/pan/rotate, video segment jump, face bounding boxes, batch approve/reject)
- Reconciliation, orphan cleanup, dedup, projection resync, index rebuild
- `doctor.py` full-chain health check

**Federation**
- Gateway fans out to independent nodes, merges results, degrades gracefully when a
  node dies. Gateway skips loading local models (slim mode).

---

## Architecture

```
                     ┌──────────────────────────────┐
  Browser / CLI ───► │  FastAPI  (/api/search, ...)  │
                     └──────────────┬───────────────┘
                                    │
                     ┌──────────────▼───────────────┐
                     │  Cognitive layer (optional)  │  intent → rewrite → weights
                     └──────────────┬───────────────┘
                                    │
                     ┌──────────────▼───────────────┐
                     │  Broker  (local | federated) │
                     └──────┬────────────────┬──────┘
                            │                │
                  LocalNodeClient     RemoteNodeClient ──► other nodes
                            │
              ┌─────────────▼──────────────┐
              │  SearchService             │
              │  ┌────┬────┬────┬────┐     │
              │  │ T-s│ T-c│  V │  F │     │  parallel recall
              │  └────┴────┴────┴────┘     │
              │   fold → weighted RRF      │
              └─────────────┬──────────────┘
                            │
         ┌──────────────────┴──────────────────┐
         │                                     │
   SQLite (authority)                  LanceDB (vectors + scalar projection)
   assets / tags / faces               media_vectors / face_vectors
   suggestions / audit
```

**Ports**: `Embedder`, `FaceEmbedder`, `VectorIndex`, `NodeClient`, `VlmBackend`.
Adapters are replaceable; orchestration depends only on the protocols.

---

## Quick start

### 1. Install

```bash
conda create -n polyseek python=3.10 -y
conda activate polyseek

# Install torch first, matching your CUDA
pip install torch==2.3.1 torchvision==0.18.1 --index-url https://download.pytorch.org/whl/cu121
# CPU only:
# pip install torch==2.3.1 torchvision==0.18.1 --index-url https://download.pytorch.org/whl/cpu

pip install -r requirements.txt
```

### 2. Configure

All settings use the **`MS_` prefix**. Only `MS_DATA_DIR` matters for isolation.

| Variable | Default | Purpose |
|---|---|---|
| `MS_NODE_ID` | `node-01` | Node identity |
| `MS_DATA_DIR` | `./data` | Root for `meta.db`, `lancedb/`, `annot/`, `samples/` |
| `MS_EMBED_DEVICE` | `auto` | `auto` \| `cuda` \| `cpu` |
| `MS_REMOTE_NODES` | *(empty)* | Non-empty → federated gateway mode |
| `MS_NODE_TIMEOUT` | `120` | Remote node timeout (seconds) |
| `MS_TOP_K_PER_CHANNEL` | `2000` | Recall depth per channel |
| `VLM_PROVIDERS` | `ollama` | VLM backends, comma-separated (no `MS_` prefix) |

```bash
cp .env.example .env    # then edit
```

### 3. Ingest (standalone)

```bash
export MS_NODE_ID=node-01
export MS_DATA_DIR=data
mkdir -p data/samples data/annot
# put your images/videos into data/samples

python scripts/init_db.py
python scripts/ingest_all.py data/samples --tags mylib
python scripts/ingest_faces.py data/samples
python scripts/cluster_faces.py --eps 0.6 --min-samples 2

# optional: VLM auto-tagging (requires Ollama running)
python scripts/annotate_vlm.py --providers ollama --concurrency 2 \
    --cache data/annot/vlm_cache.jsonl
python scripts/annotate_vlm.py --apply --cache data/annot/vlm_cache.jsonl
python scripts/approve_all_ai.py

python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py
python scripts/doctor.py

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>.

**Windows CMD** — use `set MS_DATA_DIR=data` (no spaces around `=`, no quotes).
Note: `set` in **PowerShell** does *not* set environment variables; use `$env:MS_DATA_DIR="data"` there.

### 4. Federated mode (single host, multiple processes)

```bash
# terminal 1 — node A
export MS_NODE_ID=node-A MS_DATA_DIR=data-a
uvicorn app.main:app --port 8001

# terminal 2 — node B
export MS_NODE_ID=node-B MS_DATA_DIR=data-b
uvicorn app.main:app --port 8002

# terminal 3 — gateway (no local models loaded)
export MS_NODE_ID=broker MS_DATA_DIR=data-broker
export MS_REMOTE_NODES=node-A=http://127.0.0.1:8001,node-B=http://127.0.0.1:8002
python scripts/init_db.py
uvicorn app.main:app --port 8000
```

Each node needs its own `MS_DATA_DIR` and its own ingest run. Search on port 8000
returns a merged result set; kill node A and the gateway still serves node B.

---

## API

### `POST /api/search`

```json
{
  "semantic_text": "red jacket, conference stage",
  "filters": { "tags_any": ["indoor"], "media_type": "image", "mode": "both" },
  "fusion": { "weights": { "visual": 1.0, "semantic": 1.2, "filter": 1.0, "face": 1.0 }, "rrf_k": 60 },
  "top_k": 20,
  "per_asset_limit": 1
}
```

`visual_image` / `face_image` accept base64. Response includes `channels` (per-channel
hits + latency), `errors`, `items`, and in federated mode `nodes_queried` /
`nodes_responded` / `degraded`.

### `POST /api/smart_search`

```json
{ "text": "find the person speaking in the meeting room last week", "enable_rag": true, "top_k": 10 }
```

Returns `cognitive_plan` (rewritten query, extracted tags, adjusted weights),
`ai_summary`, and the underlying `search_result`. If the LLM is unavailable the service
**degrades to plain retrieval** rather than failing.

### Others

`POST /api/search/stream` (SSE) · `GET /api/admin/assets` · `GET /api/admin/suggestions`
· `POST /api/admin/persons/merge` · `POST /api/admin/persons/split` ·
`GET /api/admin/reconcile` · `GET /healthz`

---

## Evaluation

```bash
python scripts/p1_make_queries.py
python scripts/p1_build_pool.py --top-k 50 --pool-cap 120
python scripts/p1_label_server.py --port 8010   # browser labeling, WASD + 0-3
python scripts/p1_eval.py --split test
python scripts/mine_visual_tags.py --top-n 10 --with-margin
```

`mine_visual_tags.py` reports precision, **lift** (precision ÷ base rate — high-frequency
tags score high precision by chance alone), AP@N and positive/negative similarity margin,
then emits a ready-to-paste `VISUAL` / `META_TAGS` vocabulary.

---

## Performance notes

**ONNX Runtime (InsightFace).** If you see `Applied providers: ['CPUExecutionProvider']`,
the CUDA EP failed to load — usually a CUDA/cuDNN version mismatch. Face detection on CPU
is fine for hundreds of images. To enable GPU, match versions: ORT 1.18.x → CUDA 12 + cuDNN 8;
ORT 1.19+ → CUDA 12 + cuDNN 9.

**Ollama (VLM).** On an 8 GB laptop GPU, `qwen2.5vl:7b` may partially offload to CPU, which
costs far more than the offload percentage suggests (layer execution is serial). Check with
`ollama ps` — you want `100% GPU`. Useful settings:

```bash
export OLLAMA_NUM_PARALLEL=1        # fewer KV-cache slots → more layers on GPU
export OLLAMA_CONTEXT_LENGTH=2048
export OLLAMA_FLASH_ATTENTION=1
export OLLAMA_KV_CACHE_TYPE=q8_0
export OLLAMA_DEBUG=0               # reduce log noise
ollama serve
```

If prefill is still slow, try `--max-side 768` on the client, or a smaller model
(`qwen2.5vl:3b`) — coarse visual tags rarely need 7B.

---

## Known limitations

- Gateway `/api/preview` reads local disk. Fine for single-host federation; cross-host
  deployment needs a per-node preview proxy (not implemented).
- SQLite is the current authority; PostgreSQL + Alembic are planned, not done.
- VLM queue is in-process (`asyncio`), not Celery/Redis.
- Video ingest samples at fixed fps; semantic keyframe selection is future work.
- Tag mining is unstable on small libraries (< a few hundred assets).
- **No built-in content moderation.** Local models are unfiltered; cloud providers may
  refuse content. You are responsible for lawful use and provider ToS compliance.

---

## Roadmap

- [ ] PostgreSQL + Alembic migration
- [ ] Celery / Redis task queue
- [ ] Semantic keyframe selection (cut vector volume ~80%)
- [ ] Docker Compose for multi-node deployment
- [ ] Cross-host preview proxy
- [ ] IVF_PQ index auto-rebuild at scale

---

## License

Code: **MIT** — see [LICENSE](LICENSE).

**Third-party models are NOT covered by this license.**
- **InsightFace pretrained models (`buffalo_l`) are released for non-commercial research
  purposes only.** Replace them or obtain a commercial license before commercial use.
- SigLIP 2: Apache-2.0. Qwen2.5-VL: Apache-2.0 / Qwen License (varies by size).
- Cloud VLM APIs are governed by their own terms of service.

You are responsible for the content you index and for complying with applicable laws
and model/provider licenses.

## Acknowledgements

Design informed by [immich](https://github.com/immich-app/immich),
[clip-retrieval](https://github.com/rom1504/clip-retrieval), and the RRF implementations
in Elasticsearch and Milvus.