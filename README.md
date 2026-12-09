# ScrapeX — Autonomous Web Scraping Agent

An autonomous web data extraction, multi-source research, and synthesis agent built with **FastAPI**, **LangChain / LangGraph ReAct**, **Bright Data Model Context Protocol (MCP)**, **Agent-Reach (YouTube channel)**, a lightweight **TF-IDF Semantic Tool Retriever** (< 15 MB RAM), **Supabase** caching, and a **Next.js 16** live-streaming UI.

---

## 🌟 Key Features

### 1. Bright Data MCP & Parallel Batch Scraping (`mcp_tools.py`)
- Connects to `@brightdata/mcp` over `stdio` (Node.js 22+) and converts MCP tools into LangChain `BaseTool` instances with runtime JSON Schema & Pydantic validation.
- **Batch-First Discovery**: Prioritizes `search_engine_batch` and `scrape_batch` on multi-angle or multi-URL requests to cut round-trips and stay well below the `90s` request budget.
- **Batch Schema Normalization**: Automatically normalizes plain-string query lists and object entries cleanly into Bright Data's `search_engine_batch` schema without `$defs` conflicts.
- **Per-Tool Timeouts & Rescue Fallback**: Bounds MCP calls (`25.0s` for `search_engine`, `45.0s` for `search_engine_batch` / `scrape_batch`, `35.0s` for `web_fetch` and others) and routes `search_engine` errors or timeouts to a DuckDuckGo `web_fetch` fallback (`12.0s` timeout).
- **Per-Query Budget & Circuit Breaker**: Enforces `MAX_TOOL_CALLS_PER_QUERY = 5` and blocks repeating identical failing tool arguments.

### 2. YouTube Priority Extraction via Agent-Reach (`agent_reach_tools.py`)
- Integrates `Agent-Reach`'s `YouTubeChannel` (`yt-dlp`) as `youtube_read` and `youtube_search` alongside a toggleable **YouTube** button in the chat input (`preferred_sources: ["youtube"]`).
- Extracts video titles, uploader/channel details, view counts, durations, descriptions, chapters, and English manual/auto `.vtt` subtitles (`en,en-orig`, truncated safely to `MAX_TOOL_OUTPUT_CHARS = 8000`).
- Isolates optional subtitle 429 rate-limit failures from Agent-Reach's channel cooldown state and falls back automatically to Bright Data `web_fetch` / `search_engine` if `yt-dlp` fails or is blocked.

### 3. Ultra-Lightweight TF-IDF Semantic Tool Retriever (`tool_retriever.py`)
- Uses `scikit-learn` TF-IDF cosine similarity + intent keyword boosting (`< 15 MB` RAM, zero PyTorch/CUDA bloat) so small constrained instances (such as Render's 512 MB tier) stay fast.
- Indexes active MCP tools + Agent-Reach tools while filtering out telemetry, session micro-actions, and account-disabled tools (`business_search`).
- Anchors retrieved tools (`top_k_tools` default `3`, capped at `MAX_RETRIEVED_TOOLS = 4`):
  - **YouTube queries / mode**: prioritizes `youtube_read` and `youtube_search` ahead of Bright Data fallbacks (`search_engine` / `web_fetch`).
  - **URL queries**: prioritizes `web_fetch` and `scrape_batch`.
  - **General research**: prioritizes `search_engine_batch`, `search_engine`, and `web_fetch`, keeping unrequested `youtube_*` tools out of general searches.

### 4. Dual-LLM Resilience with Sticky Per-Request Fallback (`main.py`)
- **Primary Model**: `gemini-3.1-flash-lite` (`ChatGoogleGenerativeAI`, `25.0s` timeout, `max_retries=1`).
- **Fallback Model**: `openai/gpt-oss-120b` via **Groq** (`ChatGroq`, `25.0s` timeout, `max_retries=1`).
- **Sticky Per-Request Fallback**: Uses LangGraph dynamic model selection so if `gemini-3.1-flash-lite` fails or times out once during a query, all remaining agent turns in that request stay on Groq directly without re-attempting Gemini.
- **Execution Guards**: Bounds graph depth (`MAX_GRAPH_STEPS = 14`), caps end-to-end streaming execution (`MAX_STREAM_TIMEOUT_SECONDS = 90`), handles client cancellations (`asyncio.CancelledError`), and binds ports immediately via background MCP initialization (`< 1s` `/health` availability).

### 5. Two-Tier Input Guardrails & SSRF Protection (`input_guardrails.py`)
- **Tier 1 Deterministic Rules (< 1 ms)**: Strips invisible/control characters, enforces query length (`3–1500` chars) and URL count (`<= 5`), blocks API key/token leaks (Google, Groq, OpenAI, LangSmith, Supabase, GitHub PAT, AWS, JWT) and SSN/Luhn payment card patterns, blocks non-HTTP schemes, enforces private/loopback/metadata IP SSRF protection (`validate_safe_url`), and filters obvious prompt-injection overrides.
- **Tier 2 LLM-as-a-Judge**: Classifies requests (`valid_research`, `off_topic`, `prompt_injection`, `unsafe_scraping`) using Groq `qwen/qwen3.8-27b` (`5.0s` timeout) with `gemini-3.1-flash-lite` fallback (`10.0s` timeout), `JUDGE_TIMEOUT_SECONDS = 14.0`, and fail-open fallback configurable via `GUARDRAIL_FAIL_CLOSED`.
- **Rate Limiting**: In-memory sliding-window limiter per client IP (`10` requests/minute, `X-Forwarded-For` aware).

### 6. Supabase Query Cache with Dynamic TTL (`db_cache.py`)
- **O(1) Cache Lookup**: Hashes normalized queries (`SHA-256`) scoped by `preferred_sources` into Supabase (`scrapex_queries`), offloading reads/writes with `asyncio.to_thread`.
- **Dynamic TTL**: Uses a **15-minute (`0.25h`) TTL** for volatile queries (`stock`, `price`, `today`, `live`, `news`, `crypto`, `weather`, etc.) and a **24-hour TTL** for evergreen queries.
- **Quality Gate**: Refuses to cache zero-tool hallucinations, responses shorter than `50` characters, or failure strings.
- **ISP DNS Resilience**: Automatically routes blocked `*.supabase.co` lookups to Cloudflare Anycast (`172.64.149.246`) and injects system/CA certs via `truststore` and `certifi`.

### 7. Conversational Streaming Workbench (`frontend/`)
- **Live SSE Token Streaming**: Renders `metadata`, `tool_call`, `tool_result`, incremental `token` deltas, `final_result`, `complete`, and `error` events in real time.
- **Controls & Persistence**: Toggleable **YouTube** source mode, Agent settings modal (`backendUrl`, `topK`, `temperature`), **Re-scrape Live** (`force_refresh`) button, collapsible tool trace viewer, 1-click Copy Markdown, Markdown conversation export, and browser `localStorage` session search/management (stateless per-query backend; no cross-turn LLM history).

---

## 🧰 Technology Stack

| Layer | Technologies |
| - | - |
| **Backend API** | Python 3.12, FastAPI, Uvicorn, Pydantic v2, `python-dotenv`, `truststore`, `certifi` |
| **Agent & LLMs** | LangChain, LangGraph (`create_react_agent`), `langchain-google-genai` (`gemini-3.1-flash-lite`), `langchain-groq` (`openai/gpt-oss-120b`, `qwen/qwen3.8-27b`) |
| **Scraping & Tools** | Bright Data MCP (`@brightdata/mcp` via Node.js 22+ & `mcp`), Agent-Reach (`yt-dlp`), `jsonschema` |
| **Tool Retrieval** | `scikit-learn` (`TfidfVectorizer`), `numpy` |
| **Database & Tracing** | Supabase (`supabase`), LangSmith (`LANGCHAIN_TRACING_V2`) |
| **Frontend UI** | Next.js `16.4.6` (Turbopack), React `19.3.0`, TypeScript 5, Tailwind CSS v4, `@base-ui/react`, `lucide-react`, `react-markdown`, `remark-gfm` |
| **Containers & Hosting** | Docker (`python:3.12-slim` + Node 22 + `git`), Render (backend), Vercel (frontend) |

---

## 🏗️ System Architecture

```text
┌─────────────────────────────────────────────────────────────┐
│                ScrapeX Frontend (Next.js 16)                │
│  - Conversational Workbench + YouTube Priority Toggle       │
│  - Live SSE Stream Consumer (tokens + tool execution trace) │
│  - LocalStorage Session History & Markdown Export           │
└──────────────────────────────┬──────────────────────────────┘
                               │ HTTP POST (SSE)
                               ▼
┌─────────────────────────────────────────────────────────────┐
│                   FastAPI Backend (main.py)                 │
│                                                             │
│  1. Rate Limit + Tier 1 Guards ──► PII/Secrets/SSRF (<1 ms) │
│  2. Supabase Cache Check       ──► 15m live / 24h evergreen │
│  3. Tier 2 LLM Judge           ──► Groq Qwen + Gemini       │
│  4. Semantic Tool Retriever    ──► TF-IDF top-k + YouTube   │
│  5. LangGraph ReAct Loop       ──► Gemini 3.1 Flash Lite    │
│                                    └─► Sticky Groq 120B     │
└──────────────┬───────────────────────────────┬──────────────┘
               │                               │
               ▼ (YouTube Primary)             ▼ (Web / Fallback)
┌──────────────────────────────┐ ┌────────────────────────────┐
│    Agent-Reach (yt-dlp)      │ │   Bright Data MCP Server   │
│ - youtube_read (+ VTT subs)  │ │      (@brightdata/mcp)     │
│ - youtube_search             │ │ - search_engine_batch      │
└──────────────────────────────┘ │ - search_engine (+ DDG)    │
                                 │ - web_fetch / scrape_batch │
                                 │ - scraping_browser_*       │
                                 └────────────────────────────┘
```

---

## 🔌 Backend API Reference

- **`GET /health`**: Reports readiness (`healthy` / `initializing`), `mcp_connected`, `indexed_tools`, `langsmith_tracing`, `supabase_connected`, `input_guardrails`, and `agent_reach_channels` (`["youtube"]`).
- **`POST /api/scrape`**: Synchronous JSON response (`ScrapeResponse`).
- **`POST /api/scrape/stream`**: Server-Sent Events (`text/event-stream`) emitting `metadata`, `tool_call`, `tool_result`, `token`, `final_result`, `complete`, and `error`.

**`ScrapeRequest` body fields**:
- `query` (`str`, `3–1500` chars)
- `top_k_tools` (`int`, default `3`, range `1–6`)
- `temperature` (`float`, default `0.1`, range `0.0–1.0`)
- `force_refresh` (`bool`, default `false`)
- `preferred_sources` (`List["youtube"]`, default `[]`)

---

## 📂 Project Structure

```text
Web Scraping Agent/
├── main.py                  # FastAPI server, LangGraph ReAct agent, sticky fallback & SSE stream
├── mcp_tools.py             # Bright Data MCP stdio manager, timeouts, DDG rescue & batch coercion
├── agent_reach_tools.py     # Agent-Reach YouTube tools (youtube_read/search + Bright Data fallback)
├── tool_retriever.py        # TF-IDF semantic tool index, exclusions & batch/YouTube anchor routing
├── input_guardrails.py      # Tier 1 SSRF/secrets/injection rules + Tier 2 LLM Judge
├── db_cache.py              # Supabase SHA-256 cache (dynamic 15m/24h TTL) & DNS resilience
├── requirements.txt         # Python dependencies (incl. agent-reach via GitHub)
├── dockerfile               # Production container (python:3.12-slim + Node 22 + git)
├── web_scrape_agent.ipynb   # Exploration notebook
├── .env.example             # Environment variable template
├── .gitignore               # Excludes .env, venv/, logs, frontend build artifacts
│
└── frontend/                # Next.js 16 + React 19 + Tailwind CSS v4 frontend
    ├── src/
    │   ├── app/             # App Router (page.tsx, layout.tsx, globals.css)
    │   ├── components/      # ChatInput, ChatMessage, EmptyState, Header, Sidebar, SettingsModal, SourceIcons, ui/
    │   ├── lib/             # SSE stream client (api.ts), LocalStorage persistence (storage.ts), utils.ts
    │   └── types/           # TypeScript interfaces (index.ts)
    ├── package.json
    ├── next.config.ts
    └── tsconfig.json
```

---

## 🚀 Local Development Setup

### 1. Prerequisites
- **Python**: `3.12` recommended
- **Node.js**: `v22+` (required by `@brightdata/mcp`)
- **Git**: required to install `agent-reach` from GitHub
- **API Keys**:
  - [Google AI Studio](https://aistudio.google.com/) (`GOOGLE_API_KEY`)
  - [Groq Console](https://console.groq.com/) (`GROQ_API_KEY`)
  - [Bright Data](https://brightdata.com/) (`BRIGHT_DATA_API_TOKEN`)
  - Optional: [Supabase](https://supabase.com/) (`SUPABASE_URL`, `SUPABASE_KEY`) and [LangSmith](https://smith.langchain.com/) (`LANGCHAIN_API_KEY`)

### 2. Backend Setup
1. **Create and activate a virtual environment**:
   ```bash
   python -m venv venv
   # On Windows:
   .\venv\Scripts\activate
   # On macOS/Linux:
   source venv/bin/activate
   ```
2. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
3. **Configure `.env`** (copy from `.env.example`):
   ```ini
   GOOGLE_API_KEY=your_gemini_api_key_here
   GROQ_API_KEY=your_groq_api_key_here

   BRIGHT_DATA_API_TOKEN=your_bright_data_api_token_here
   WEB_UNLOCKER_ZONE=mcp_unlocker
   BROWSER_ZONE=mcp_browser

   LANGCHAIN_TRACING_V2=true
   LANGCHAIN_ENDPOINT=https://api.smith.langchain.com
   LANGCHAIN_API_KEY=lsv2_pt_your_langsmith_key_here
   LANGCHAIN_PROJECT=ScrapeX-Agent

   SUPABASE_URL=https://your-project-id.supabase.co
   SUPABASE_KEY=your_supabase_anon_or_service_key_here
   ```
4. **Start the FastAPI backend**:
   ```bash
   python main.py
   ```
   Binds to `http://localhost:8000` immediately and connects Bright Data MCP + Agent-Reach in the background.

### 3. Frontend Setup
1. **Install and run in `frontend/`**:
   ```bash
   cd frontend
   npm install
   npm run dev
   ```
2. Optionally set `frontend/.env.local` (`NEXT_PUBLIC_BACKEND_URL=http://localhost:8000`), then open [http://localhost:3000](http://localhost:3000).

---

## 🌐 Production Deployment

### Backend on Render (Docker)
1. Create a **Web Service** on [Render](https://dashboard.render.com/) connected to your GitHub repo.
2. Select **Docker** runtime:
   - **Dockerfile Path**: `./dockerfile`
   - **Instance Type**: Free or Starter (512 MB RAM supported via TF-IDF retrieval)
3. Configure your environment variables (`GOOGLE_API_KEY`, `GROQ_API_KEY`, `BRIGHT_DATA_API_TOKEN`, `WEB_UNLOCKER_ZONE`, `BROWSER_ZONE`, and optional `SUPABASE_*` / `LANGCHAIN_*`).

### Frontend on Vercel
1. Import the repository in [Vercel](https://vercel.com/) with **Root Directory** set to `frontend`.
2. Add `NEXT_PUBLIC_BACKEND_URL` pointing to your Render backend URL and deploy.

---

## 🔍 Observability & Example Queries

- **Browser DevTools Network (`Fetch/XHR` → `EventStream`)**: Inspect live `metadata`, `tool_call`, `tool_result`, `token`, `final_result`, and `complete` events on `/api/scrape/stream`.
- **LangSmith Tracing**: Set `LANGCHAIN_TRACING_V2=true` and `LANGCHAIN_API_KEY` to inspect per-node latencies and tool runs.

Example prompts:
- **YouTube Video & Transcripts** *(toggle **YouTube** or paste a URL)*:
  > *"Summarize the key points and chapters from https://www.youtube.com/watch?v=jNQXAC9IVRw"*
- **Multi-Angle Market Research**:
  > *"Find the top 5 noise-cancelling headphones on Amazon and compare prices, specifications, and user consensus."*
- **Community Discussions**:
  > *"What are developers discussing on Reddit about AI coding agents and LangGraph?"*

---

## 🛡️ License

This project is licensed under the MIT License.
