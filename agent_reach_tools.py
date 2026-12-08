import json
import asyncio
import logging
from typing import Any, Dict, List, Optional, Type

from pydantic import BaseModel, Field
from langchain_core.tools import BaseTool

from agent_reach.channels.youtube import YouTubeChannel
from agent_reach.runtime import dispatch

from input_guardrails import validate_safe_url
from mcp_tools import MAX_TOOL_OUTPUT_CHARS

logger = logging.getLogger("agent-reach-tools")


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
class YouTubeReadInput(BaseModel):
    target: str = Field(..., description="YouTube video URL (https://www.youtube.com/watch?v=...) or 11-character video ID")
    include_subtitles: bool = Field(default=True, description="Also extract video captions/transcript when available")


class YouTubeSearchInput(BaseModel):
    query: str = Field(..., description="Search keywords for finding YouTube videos")
    limit: int = Field(default=5, ge=1, le=10, description="Maximum number of video results (1-10)")


# ---------------------------------------------------------------------------
# Shared Helpers (Budget, Formatting, Bright Data MCP Fallback)
# ---------------------------------------------------------------------------
def _truncate(text: str) -> str:
    if len(text) > MAX_TOOL_OUTPUT_CHARS:
        return text[:MAX_TOOL_OUTPUT_CHARS] + f"\n\n... [TRUNCATED to {MAX_TOOL_OUTPUT_CHARS} chars] ..."
    return text


def _format_items(header: str, items: List[Dict[str, Any]], extra_text: str = "") -> str:
    parts = [header]
    for idx, item in enumerate(items, 1):
        title = item.get("title") or "Untitled"
        url = item.get("url") or ""
        author = item.get("author") or ""
        published = item.get("published_at") or ""
        meta_bits = [b for b in (author, published) if b]
        raw = item.get("raw") or {}
        if isinstance(raw, dict):
            for key in ("duration", "view_count"):
                if raw.get(key) is not None:
                    meta_bits.append(f"{key}: {raw[key]}")
        body = (item.get("text") or "").strip()
        block = f"### {idx}. {title}\nURL: {url}"
        if meta_bits:
            block += f"\nMeta: {' | '.join(meta_bits)}"
        if body:
            block += f"\n\n{body}"
        parts.append(block)
    if extra_text:
        parts.append(extra_text)
    return _truncate("\n\n".join(parts))


class _AgentReachBaseTool(BaseTool):
    fallback_fetch: Optional[Any] = Field(default=None, exclude=True)
    fallback_search: Optional[Any] = Field(default=None, exclude=True)
    budget: Optional[Dict[str, Any]] = Field(default=None, exclude=True)

    def _run(self, *args, **kwargs):
        raise NotImplementedError("Use async execution for Agent-Reach tools.")

    def _reserve_budget(self, clean_args: Dict[str, Any]) -> tuple[str, Optional[str]]:
        call_sig = f"{self.name}:{json.dumps(clean_args, sort_keys=True, default=str)}"
        if self.budget is None:
            return call_sig, None
        if call_sig in self.budget.get("failed_calls", set()):
            return call_sig, (
                f"Circuit Breaker on '{self.name}': Identical parameters already failed in this query. "
                "Do NOT repeat this call; use another source or synthesize your answer."
            )
        if self.budget.get("calls", 0) >= self.budget.get("max_calls", 5):
            return call_sig, (
                "Tool Limit Reached: Maximum tool calls per query exceeded. "
                "Stop calling tools and synthesize your final answer now."
            )
        self.budget["calls"] = self.budget.get("calls", 0) + 1
        return call_sig, None

    def _record_failure(self, call_sig: str):
        if self.budget is not None:
            self.budget.setdefault("failed_calls", set()).add(call_sig)

    async def _fallback_via_brightdata_fetch(self, url: str, reason: str) -> Optional[str]:
        if not self.fallback_fetch:
            return None
        url_err = validate_safe_url(url)
        if url_err:
            return f"URL Validation Error: {url_err}"
        logger.warning(f"{self.name} switching to Bright Data web_fetch fallback ({reason}) -> {url}")
        res = await self.fallback_fetch._arun(url=url)
        if res and not res.startswith(("Tool Execution Error", "Schema Validation Error", "Circuit Breaker", "Tool Limit Reached")):
            return _truncate(
                f"[Bright Data Fallback ({reason}) — extracted page metadata/content; do NOT retry the same video again]:\n{res}"
            )
        return None

    async def _fallback_via_brightdata_search(self, query: str, reason: str) -> Optional[str]:
        if not self.fallback_search:
            return None
        logger.warning(f"{self.name} switching to Bright Data search_engine fallback ({reason}) -> {query}")
        res = await self.fallback_search._arun(query=query)
        if res and not res.startswith(("Tool Execution Error", "Schema Validation Error", "Circuit Breaker", "Tool Limit Reached")):
            return _truncate(f"[Bright Data Fallback ({reason})]:\n{res}")
        return None


# ---------------------------------------------------------------------------
# YouTube Tools (Agent-Reach Primary -> Bright Data MCP Fallback)
# ---------------------------------------------------------------------------
class YouTubeReadTool(_AgentReachBaseTool):
    name: str = "youtube_read"
    description: str = (
        "Read a YouTube video's title, channel, metadata, description, and full transcript/subtitles "
        "via Agent-Reach (with automatic Bright Data fallback if blocked)."
    )
    args_schema: Type[BaseModel] = YouTubeReadInput

    async def _arun(self, target: str, include_subtitles: bool = True) -> str:
        clean_target = target.strip()
        call_sig, guard_err = self._reserve_budget({"target": clean_target, "include_subtitles": include_subtitles})
        if guard_err:
            return guard_err

        if "://" in clean_target:
            if "youtube.com" not in clean_target.lower() and "youtu.be" not in clean_target.lower():
                self._record_failure(call_sig)
                return "Invalid YouTube URL. Please provide a youtube.com or youtu.be link, or use web_fetch for other sites."
            url_err = validate_safe_url(clean_target)
            if url_err:
                self._record_failure(call_sig)
                return f"Unsafe URL blocked: {url_err}"

        yt = YouTubeChannel()
        try:
            read_resp = await asyncio.wait_for(
                asyncio.to_thread(dispatch.run_action, yt, "read", {"target": clean_target}, timeout=20.0),
                timeout=22.0,
            )
            if read_resp.get("ok") and read_resp.get("items"):
                transcript_section = ""
                if include_subtitles:
                    # Run optional caption fetch outside dispatch cooldown tracking so /api/timedtext 429s
                    # never trigger a 1-hour global YouTube cooldown against metadata read/search.
                    try:
                        sub_items = await asyncio.wait_for(
                            asyncio.to_thread(yt._ytdlp_subtitle, target=clean_target, lang="en,en-orig", timeout=12.0),
                            timeout=14.0,
                        )
                        if sub_items:
                            sub_text = (sub_items[0].get("text") or "").strip()
                            if sub_text:
                                transcript_section = f"### Transcript / Subtitles\n{sub_text}"
                    except Exception as sub_exc:
                        logger.info(f"YouTube subtitles unavailable for {clean_target}: {sub_exc}")
                        transcript_section = (
                            "### Transcript / Subtitles\n"
                            "[Subtitles unavailable or rate-limited on YouTube; use the extracted metadata, "
                            "description, and chapters above instead of retrying this video.]"
                        )
                return _format_items("[Agent-Reach YouTube Extraction]", read_resp["items"], transcript_section)

            err_msg = (read_resp.get("error") or {}).get("message") or "Agent-Reach YouTube extraction failed"
        except Exception as exc:
            err_msg = str(exc)

        # Bright Data MCP fallback
        fb_url = clean_target if clean_target.startswith("http") else f"https://www.youtube.com/watch?v={clean_target}"
        fb_out = await self._fallback_via_brightdata_fetch(fb_url, err_msg)
        if fb_out:
            return fb_out

        self._record_failure(call_sig)
        return f"YouTube extraction failed ({err_msg}) and Bright Data fallback could not retrieve the page."


class YouTubeSearchTool(_AgentReachBaseTool):
    name: str = "youtube_search"
    description: str = (
        "Search YouTube videos by topic or keywords via Agent-Reach "
        "(with automatic Bright Data fallback if rate-limited or blocked)."
    )
    args_schema: Type[BaseModel] = YouTubeSearchInput

    async def _arun(self, query: str, limit: int = 5) -> str:
        clean_q = query.strip()
        call_sig, guard_err = self._reserve_budget({"query": clean_q, "limit": limit})
        if guard_err:
            return guard_err

        yt = YouTubeChannel()
        try:
            resp = await asyncio.wait_for(
                asyncio.to_thread(dispatch.run_action, yt, "search", {"query": clean_q, "limit": limit}, timeout=20.0),
                timeout=22.0,
            )
            if resp.get("ok") and resp.get("items"):
                return _format_items(f"[Agent-Reach YouTube Search: '{clean_q}']", resp["items"])
            err_msg = (resp.get("error") or {}).get("message") or "Agent-Reach YouTube search returned no items"
        except Exception as exc:
            err_msg = str(exc)

        fb_out = await self._fallback_via_brightdata_search(f"site:youtube.com {clean_q}", err_msg)
        if fb_out:
            return fb_out

        self._record_failure(call_sig)
        return f"YouTube search failed ({err_msg}) and Bright Data fallback returned no results."


def build_agent_reach_tools(fallback_fetch: Optional[Any] = None, fallback_search: Optional[Any] = None) -> List[BaseTool]:
    """Builds Agent-Reach YouTube LangChain tools wired with Bright Data MCP fallbacks."""
    return [
        YouTubeReadTool(fallback_fetch=fallback_fetch, fallback_search=fallback_search),
        YouTubeSearchTool(fallback_fetch=fallback_fetch, fallback_search=fallback_search),
    ]
