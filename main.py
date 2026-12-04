import os
import sys

# Configure Windows SSL certificate verification using truststore and certifi
try:
    import certifi
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
except ImportError:
    pass

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import json
import time
import asyncio
import logging
import datetime
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Dict, Any, Optional

from fastapi import FastAPI, HTTPException, status, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from dotenv import load_dotenv
load_dotenv()

from langchain_groq import ChatGroq
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.prebuilt import create_react_agent
from langgraph.errors import GraphRecursionError
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage, HumanMessage

# Import our modular components
from tool_retriever import SemanticToolRetriever, MAX_RETRIEVED_TOOLS
from mcp_tools import BrightDataMCPManager
from db_cache import db_cache
from input_guardrails import (
    run_fast_guardrails,
    evaluate_query_with_llm_judge,
    get_friendly_refusal,
    GuardrailViolation,
)

MAX_GRAPH_STEPS = 10          # Hard LangGraph step cap to prevent infinite tool loops
MAX_TOOL_CALLS_PER_QUERY = 5  # Hard per-query tool execution cap

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("web-scraper-api")

# Filter out non-fatal MCP notification validation warnings
class MCPNotificationFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Suppress the noisy progress notification validation warning
        if "Failed to validate notification" in record.getMessage():
            return False
        return True

# Apply the filter to the root and mcp loggers
logging.getLogger().addFilter(MCPNotificationFilter())
logging.getLogger("mcp").addFilter(MCPNotificationFilter())

# ---------------------------------------------------------------------------
# Global Application State Container
# ---------------------------------------------------------------------------
class AppState:
    mcp_manager: Optional[BrightDataMCPManager] = None
    retriever: Optional[SemanticToolRetriever] = None

state = AppState()

# ---------------------------------------------------------------------------
# Background Resource Initialization
# ---------------------------------------------------------------------------
async def init_background_resources():
    """
    Connects to Bright Data MCP and builds the semantic tool index.
    Runs asynchronously in the background so Uvicorn opens the listening
    port immediately (< 1s), preventing cloud port-detection timeouts.
    """
    logger.info("Initializing Bright Data MCP Manager in background...")
    state.mcp_manager = BrightDataMCPManager()
    
    try:
        all_tools = await state.mcp_manager.connect_and_get_all_tools()
        logger.info(f"Loaded {len(all_tools)} tools from MCP server.")

        logger.info("Building semantic index for tools...")
        state.retriever = SemanticToolRetriever()
        state.retriever.index_tools(all_tools)
        logger.info("Semantic tool index is ready and active.")
    except Exception as e:
        logger.critical(f"Failed to initialize MCP or Tool Index: {e}", exc_info=True)

# ---------------------------------------------------------------------------
# Lifespan: Server Startup & Shutdown
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manages long-lived resources. Launches background initialization so
    HTTP port is bound and active immediately upon container launch.
    """
    init_task = asyncio.create_task(init_background_resources())

    yield  # Port is open immediately!

    logger.info("Shutting down Bright Data MCP connection...")
    if not init_task.done():
        init_task.cancel()
    if state.mcp_manager:
        await state.mcp_manager.close()
    logger.info("Shutdown complete.")


# ---------------------------------------------------------------------------
# FastAPI Application Declaration
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Intelligent Web Scraper Agent API",
    description="Production-grade ReAct agent with dynamic semantic tool filtering via Bright Data MCP",
    version="1.0.0",
    lifespan=lifespan
)

# Production CORS Middleware (configure allowed origins for your frontend)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Replace with specific frontend URL in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# In-Memory Rate Limiter (Sliding Window per Client IP)
# ---------------------------------------------------------------------------
class InMemoryRateLimiter:
    """Sliding-window in-memory rate limiter per client IP address."""
    def __init__(self, requests_per_minute: int = 10):
        self.rate_limit = requests_per_minute
        self.window = 60.0  # seconds
        self.history: dict[str, list[float]] = defaultdict(list)

    def check(self, ip: str) -> bool:
        now = time.time()
        # Evict timestamps outside the active sliding window
        valid = [t for t in self.history[ip] if now - t < self.window]
        if len(valid) >= self.rate_limit:
            self.history[ip] = valid
            return False
        valid.append(now)
        self.history[ip] = valid
        return True

rate_limiter = InMemoryRateLimiter(requests_per_minute=10)

async def check_rate_limit(request: Request):
    """Enforces rate limit using client IP or X-Forwarded-For header."""
    forwarded = request.headers.get("x-forwarded-for")
    client_ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
    if not rate_limiter.check(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. You can make at most 10 requests per minute. Please wait before retrying."
        )

# ---------------------------------------------------------------------------
# Request & Response Schemas
# ---------------------------------------------------------------------------
class ScrapeRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=3,
        max_length=1500,
        description="Search or scraping query (3 to 1500 characters)",
        json_schema_extra={"example": "Find top rated noise cancelling headphones on Amazon and compare prices"}
    )
    top_k_tools: int = Field(default=3, ge=1, le=6, description="Number of semantic tools to retrieve")
    temperature: float = Field(default=0.1, ge=0.0, le=1.0)
    force_refresh: bool = Field(default=False, description="Bypass cache and force a live agent re-scrape")

class ScrapeResponse(BaseModel):
    query: str
    selected_tools: list[str]
    result: str
    execution_time_seconds: float


# ---------------------------------------------------------------------------
# Agent Factory Helper
# ---------------------------------------------------------------------------
def build_request_agent(query: str, top_k: int, temperature: float):
    if not state.retriever or not state.retriever.tools:
        raise HTTPException(
            status_code=503, 
            detail="Tool retriever is still initializing MCP tools. Please retry in a few seconds."
        )

    capped_top_k = min(top_k, MAX_RETRIEVED_TOOLS)
    raw_selected_tools = state.retriever.get_relevant_tools(query, top_k=capped_top_k)
    # Isolate per-request call count & failure circuit-breaker budget on shallow copies
    request_budget = {"calls": 0, "max_calls": MAX_TOOL_CALLS_PER_QUERY, "failed_calls": set()}
    selected_tools = [t.model_copy(update={"budget": request_budget}) for t in raw_selected_tools]
    current_date = datetime.datetime.now().strftime("%B %d, %Y")

    # 1. Primary Model: Gemini 3.1 Flash Lite (Fast & cost-effective)
    primary_llm = ChatGoogleGenerativeAI(
        model="gemini-3.1-flash-lite",
        google_api_key=os.getenv("GOOGLE_API_KEY"),
        temperature=temperature,
        max_retries=1  # Fail fast to trigger fallback without long retry hangs
    )

    # 2. Fallback Model: Groq GPT-OSS 120B (Takes over when Gemini hits limits/overload/geo-block)
    fallback_llm = ChatGroq(
        groq_api_key=os.getenv("GROQ_API_KEY"),
        model_name="openai/gpt-oss-120b",
        temperature=temperature,
        max_retries=1
    )

    llm_with_fallback = primary_llm.with_fallbacks([fallback_llm])

    system_prompt = f"""You are ScrapeX, an autonomous web scraping, extraction, and research agent. Today's date is {current_date}.

CRITICAL WORKFLOW RULES:
1. DIRECT URL EXTRACTION (TOP PRIORITY):
   - If the user provides or mentions a direct URL (e.g. starting with http:// or https://, like https://groww.in/share-market-today):
   - You MUST call `web_fetch(url=...)` directly on that URL as your FIRST step!
   - NEVER call `search_engine` to search for a URL the user has already explicitly given you.

2. SEARCH & DISCOVERY (ONLY WHEN NO URL IS GIVEN):
   - When no specific link is provided by the user, use `search_engine(query=...)` to discover relevant links and sources.
   - For queries targeting specific sites, use queries like: `site:reddit.com <topic>`.
   - Once search results return candidate URLs, call `web_fetch(url=...)` on the top result to read the full page, tables, or discussions.
   - For LinkedIn company/personnel searches, use `business_search`.

3. STRICT ERROR & BUDGET RULES:
   - You have a strict limit of {MAX_TOOL_CALLS_PER_QUERY} tool calls per query.
   - If a tool returns a Schema Validation Error or Circuit Breaker, do NOT retry the exact same parameters. Adjust or synthesize immediately.

4. FINAL SYNTHESIS:
   - Provide direct, well-structured summaries with key numbers, tables, and insights.
   - Always cite source URLs in Markdown format [Source Name](URL)."""

    agent = create_react_agent(
        model=llm_with_fallback,
        tools=selected_tools,
        prompt=system_prompt
    )
    return agent, [t.name for t in selected_tools]

def extract_text_content(content: Any) -> str:
    """Safely normalizes string or block-list content from LangChain/Gemini into a plain string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # Extract and join all text blocks
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif isinstance(item, dict):
                continue  # Ignore non-text blocks (e.g., thinking/metadata)
            elif isinstance(item, str):
                parts.append(item)
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
async def _prepare_request(request: ScrapeRequest) -> tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """
    Runs Tier 1 fast guardrails, checks Supabase cache, then runs Tier 2 LLM Judge.
    Returns (clean_query, cached_row, friendly_refusal).
    """
    try:
        clean_query = run_fast_guardrails(request.query)
    except GuardrailViolation as exc:
        logger.warning(f"Tier 1 guardrail blocked query: {exc.internal_reason}")
        return "", None, exc.user_message

    cached = db_cache.get_cached_result(clean_query, force_refresh=request.force_refresh)
    if cached:
        return clean_query, cached, None

    verdict = await evaluate_query_with_llm_judge(clean_query)
    if not verdict.allowed:
        logger.warning(f"LLM Judge blocked query ({verdict.category}): {verdict.reason}")
        return clean_query, None, get_friendly_refusal(verdict.category)

    return clean_query, None, None


def _sse_single_response(text: str, selected_tools: Optional[list[str]] = None, cached: bool = False) -> StreamingResponse:
    """Streams a single immediate Markdown response (used for cache hits and guardrail replies)."""
    async def single_event_generator() -> AsyncGenerator[str, None]:
        meta: Dict[str, Any] = {"selected_tools": selected_tools or []}
        if cached:
            meta["cached"] = True
        yield f"event: metadata\ndata: {json.dumps(meta)}\n\n"
        yield f"event: final_result\ndata: {json.dumps({'text': text})}\n\n"
        yield "event: complete\ndata: {}\n\n"

    return StreamingResponse(
        single_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


@app.get("/health", tags=["System"])
async def health_check():
    """Health probe for container orchestrators (Render, Docker, Kubernetes)."""
    is_ready = state.retriever is not None and len(state.retriever.tools) > 0
    return {
        "status": "healthy" if is_ready else "initializing",
        "mcp_connected": state.mcp_manager is not None and state.mcp_manager.session is not None,
        "indexed_tools": len(state.retriever.tools) if state.retriever else 0,
        "langsmith_tracing": os.getenv("LANGCHAIN_TRACING_V2", "false").lower() == "true",
        "supabase_connected": db_cache.client is not None,
        "input_guardrails": True,
    }


@app.post("/api/scrape", response_model=ScrapeResponse, dependencies=[Depends(check_rate_limit)], tags=["Scraping"])
async def execute_scrape(request: ScrapeRequest):
    clean_query, cached, refusal_reply = await _prepare_request(request)
    if refusal_reply:
        return ScrapeResponse(
            query=request.query,
            selected_tools=[],
            result=refusal_reply,
            execution_time_seconds=0.01
        )
    if cached:
        cached_result = cached.get("result", "") + "\n\n*(⚡ Served from ScrapeX Supabase Cache)*"
        return ScrapeResponse(
            query=clean_query,
            selected_tools=cached.get("selected_tools", []),
            result=cached_result,
            execution_time_seconds=0.01
        )

    start_time = datetime.datetime.now()
    agent, selected_tools = build_request_agent(clean_query, request.top_k_tools, request.temperature)

    try:
        run_config = {
            "recursion_limit": MAX_GRAPH_STEPS,
            "tags": ["scrapex-agent"],
            "metadata": {"selected_tools": selected_tools, "top_k": request.top_k_tools, "force_refresh": request.force_refresh}
        }
        response = await agent.ainvoke({"messages": [("human", clean_query)]}, config=run_config)
        raw_content = response["messages"][-1].content
        
        final_message = extract_text_content(raw_content)
        duration = (datetime.datetime.now() - start_time).total_seconds()

        # Count verified tool executions
        tool_calls_count = sum(
            len(m.tool_calls) for m in response.get("messages", [])
            if isinstance(m, AIMessage) and getattr(m, "tool_calls", None)
        )

        # Save to Supabase only if verified and high quality
        db_cache.save_query(clean_query, final_message, selected_tools, round(duration, 2), tool_calls_count=tool_calls_count)

        return ScrapeResponse(
            query=clean_query,
            selected_tools=selected_tools,
            result=final_message,
            execution_time_seconds=round(duration, 2)
        )
    except GraphRecursionError:
        logger.warning(f"Agent reached max recursion limit ({MAX_GRAPH_STEPS} steps) for query: '{clean_query[:50]}'")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Agent hit the maximum execution step limit without converging. Please try a more specific query or direct URL."
        )
    except Exception as e:
        logger.error(f"Error during agent invocation: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Agent execution failed: {str(e)}"
        )

@app.post("/api/scrape/stream", dependencies=[Depends(check_rate_limit)], tags=["Scraping"])
async def stream_scrape(request: ScrapeRequest):
    """
    Server-Sent Events (SSE) streaming endpoint.
    Emits real-time progress events: tool calls, tool returns, and final chunks.
    Enforces Tier 1 + LLM Judge guardrails and checks Supabase cache before scraping.
    """
    clean_query, cached, refusal_reply = await _prepare_request(request)
    if refusal_reply:
        return _sse_single_response(refusal_reply)
    if cached:
        cached_text = cached.get("result", "") + "\n\n*(⚡ Served from ScrapeX Supabase Cache)*"
        return _sse_single_response(cached_text, selected_tools=cached.get("selected_tools", []), cached=True)

    # 2. Live Agent Scrape
    start_time = datetime.datetime.now()
    agent, selected_tools = build_request_agent(clean_query, request.top_k_tools, request.temperature)

    async def event_generator() -> AsyncGenerator[str, None]:
        # Emit initial metadata
        yield f"event: metadata\ndata: {json.dumps({'selected_tools': selected_tools})}\n\n"

        final_synthesized_text = ""
        tool_calls_count = 0
        streamed_tokens = False
        try:
            run_config = {
                "recursion_limit": MAX_GRAPH_STEPS,
                "tags": ["scrapex-agent"],
                "metadata": {"selected_tools": selected_tools, "top_k": request.top_k_tools, "force_refresh": request.force_refresh}
            }
            async for mode, data in agent.astream(
                {"messages": [("human", clean_query)]},
                stream_mode=["messages", "updates"],
                config=run_config,
            ):
                if mode == "messages":
                    msg, meta = data
                    if (
                        meta.get("langgraph_node") == "agent"
                        and isinstance(msg, AIMessageChunk)
                        and not getattr(msg, "tool_call_chunks", None)
                        and not getattr(msg, "tool_calls", None)
                    ):
                        delta = extract_text_content(msg.content)
                        if delta:
                            streamed_tokens = True
                            final_synthesized_text += delta
                            yield f"event: token\ndata: {json.dumps({'delta': delta})}\n\n"

                elif mode == "updates":
                    if "agent" in data:
                        for msg in data["agent"].get("messages", []):
                            if isinstance(msg, AIMessage) and msg.tool_calls:
                                # Discard any intermediate pre-tool preface before final synthesis
                                final_synthesized_text = ""
                                streamed_tokens = False
                                tool_calls_count += len(msg.tool_calls)
                                for tc in msg.tool_calls:
                                    payload = {"tool": tc.get("name"), "args": tc.get("args")}
                                    yield f"event: tool_call\ndata: {json.dumps(payload)}\n\n"
                            elif isinstance(msg, AIMessage) and not msg.tool_calls:
                                full_text = extract_text_content(msg.content)
                                if full_text and not streamed_tokens:
                                    final_synthesized_text = full_text
                                    yield f"event: final_result\ndata: {json.dumps({'text': full_text})}\n\n"
                                elif full_text:
                                    final_synthesized_text = full_text

                    if "tools" in data:
                        for msg in data["tools"].get("messages", []):
                            if isinstance(msg, ToolMessage):
                                preview = (msg.content[:200] + "...") if len(msg.content) > 200 else msg.content
                                payload = {"tool": msg.name, "preview": preview, "length": len(msg.content)}
                                yield f"event: tool_result\ndata: {json.dumps(payload)}\n\n"

            # Persist into Supabase ONLY if verified with real tools and no failure markers
            if final_synthesized_text:
                duration = (datetime.datetime.now() - start_time).total_seconds()
                db_cache.save_query(
                    clean_query,
                    final_synthesized_text,
                    selected_tools,
                    round(duration, 2),
                    tool_calls_count=tool_calls_count
                )

            yield "event: complete\ndata: {}\n\n"

        except GraphRecursionError:
            logger.warning(f"Stream hit max recursion limit ({MAX_GRAPH_STEPS} steps) on query: '{clean_query[:50]}'")
            yield f"event: error\ndata: {json.dumps({'error': f'Stopped after reaching the maximum step limit ({MAX_GRAPH_STEPS}) to prevent an infinite loop. Please refine your query or retry.'})}\n\n"
        except Exception as err:
            logger.error(f"Stream error: {err}", exc_info=True)
            yield f"event: error\ndata: {json.dumps({'error': str(err)})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disables proxy buffering (e.g. Nginx)
        }
    )


# ---------------------------------------------------------------------------
# CLI Direct Execution
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
