import numpy as np
import logging
from typing import List, Optional
from langchain_core.tools import BaseTool
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

logger = logging.getLogger("tool-retriever")

# Hard cap on tools passed per LLM turn to limit token usage and prevent tool-choice confusion
MAX_RETRIEVED_TOOLS = 4

# Tools excluded from general retrieval: third-party LLM proxies, telemetry,
# and stateful browser micro-actions that fail without an active session.
EXCLUDED_TOOLS = {
    "chatgpt_ai_insights",
    "ask_brightdata_assistant",
    "session_stats",
    "business_search",  # Account-disabled (beta requires business email)
    "list_dataset_fields",
    "search_dataset",
    "refresh_scrapers",
    "get_scraper_details",
    "run_scraper",
    "get_scraper_progress",
    "get_scraper_results",
    "scraping_browser_go_back",
    "scraping_browser_go_forward",
    "scraping_browser_scroll",
    "scraping_browser_scroll_to_ref",
    "scraping_browser_click_ref",
    "scraping_browser_hover_ref",
    "scraping_browser_type_ref",
    "scraping_browser_fill_form",
    "scraping_browser_wait_for_ref",
    "scraping_browser_network_requests",
    "scraping_browser_screenshot",
    "scraping_browser_snapshot",
    "scraping_browser_get_html",
}

YOUTUBE_TOOLS = {"youtube_read", "youtube_search"}
BROWSER_SESSION_TOOLS = {"scraping_browser_navigate", "scraping_browser_get_text"}
BROWSER_INTENT_KEYWORDS = ("browser", "javascript", "dynamic", "interact", "render", "spa", "click")

# Synthetic intent keywords to boost TF-IDF cosine similarity
INTENT_BOOSTS = {
    "youtube_read": "youtube video link url watch transcript subtitles captions channel summary describe",
    "youtube_search": "youtube search find videos tutorials talks reviews channel",
    "search_engine": "search Google Bing web results find products find news prices lookup articles reddit forums query information stock market top gainers tickers",
    "web_fetch": "scrape read webpage URL article content full text product details reddit comments forum threads table data markdown html",
    "search_engine_batch": "run multiple parallel search queries on Google Bing at once compare multiple topics",
    "scrape_batch": "scrape fetch multiple URLs web pages in parallel at once compare links",
    "business_search": "linkedin executives employees founders company profile people staff directory job titles organization",
    "scraping_browser_navigate": "open dynamic javascript single page application SPA interactive website render DOM bypass protection",
    "scraping_browser_get_text": "read rendered text from active browser session dynamic content",
    "search_scrapers": "find pre-built scraper for amazon linkedin instagram reviews datasets crawlers",
}


class SemanticToolRetriever:
    """
    Lightweight, high-speed semantic tool retriever.
    Uses TF-IDF vectorization with intent keyword boosting to select a bounded
    set of relevant tools per query with negligible RAM footprint (< 15 MB).
    """
    def __init__(self):
        self.tfidf = TfidfVectorizer(stop_words="english")
        self.corpus_vectors = None
        self.tools: List[BaseTool] = []

    def index_tools(self, tools: List[BaseTool]):
        self.tools = [t for t in tools if t.name not in EXCLUDED_TOOLS]
        corpus = []

        for tool in self.tools:
            boost = INTENT_BOOSTS.get(tool.name, "")
            text = f"Tool: {tool.name}. Keywords: {boost}. Description: {tool.description}"
            corpus.append(text)

        self.corpus_vectors = self.tfidf.fit_transform(corpus)
        logger.info(f"Successfully indexed {len(self.tools)} tools into semantic retriever (RAM: < 15MB).")

    def get_relevant_tools(
        self,
        query: str,
        top_k: int = 3,
        preferred_sources: Optional[List[str]] = None,
    ) -> List[BaseTool]:
        if not self.tools or self.corpus_vectors is None:
            return []

        q_lower = query.lower()
        sources = {s.lower() for s in (preferred_sources or [])}
        want_youtube = "youtube" in sources or any(k in q_lower for k in ("youtube.com", "youtu.be", "youtube"))

        # Ensure YouTube channel AND Bright Data fallback tools fit together
        min_needed = 4 if want_youtube else 1
        max_cap = MAX_RETRIEVED_TOOLS
        effective_k = max(min(top_k, max_cap), min_needed)
        capped_k = max(1, min(effective_k, max_cap, len(self.tools)))

        allow_browser = any(kw in q_lower for kw in BROWSER_INTENT_KEYWORDS)
        has_url = "http://" in q_lower or "https://" in q_lower

        query_vec = self.tfidf.transform([query])
        sim_scores = cosine_similarity(query_vec, self.corpus_vectors)[0]
        ranked_indices = np.argsort(sim_scores)[::-1]

        # Build prioritized anchor order: YouTube Agent-Reach tools when active;
        # otherwise prioritize batch + core Bright Data tools so multi-angle queries resolve in 1-2 turns.
        anchor_order: List[str] = []
        if want_youtube:
            anchor_order.extend(["youtube_read", "youtube_search"])
            anchor_order.extend(["web_fetch", "search_engine"] if has_url else ["search_engine", "web_fetch"])
        elif has_url:
            anchor_order.extend(["web_fetch", "scrape_batch", "search_engine", "search_engine_batch"])
        else:
            anchor_order.extend(["search_engine_batch", "search_engine", "web_fetch", "scrape_batch"])

        final_tools: List[BaseTool] = []
        seen_names = set()

        for anchor_name in anchor_order:
            if len(final_tools) >= capped_k:
                break
            anchor_tool = next((t for t in self.tools if t.name == anchor_name), None)
            if anchor_tool and anchor_tool.name not in seen_names:
                final_tools.append(anchor_tool)
                seen_names.add(anchor_tool.name)

        # Fill remaining slots from TF-IDF ranked matches
        for idx in ranked_indices:
            if len(final_tools) >= capped_k:
                break
            tool = self.tools[idx]
            if tool.name in seen_names:
                continue
            if not want_youtube and tool.name in YOUTUBE_TOOLS:
                continue
            if not allow_browser and tool.name in BROWSER_SESSION_TOOLS:
                continue
            if tool.name == "scraping_browser_get_text" and "scraping_browser_navigate" not in seen_names:
                nav_tool = next((t for t in self.tools if t.name == "scraping_browser_navigate"), None)
                if nav_tool and len(final_tools) + 2 <= capped_k:
                    final_tools.append(nav_tool)
                    seen_names.add(nav_tool.name)
                else:
                    continue
            final_tools.append(tool)
            seen_names.add(tool.name)

        logger.info(
            f"Retrieved {len(final_tools)}/{capped_k} tools (sources={sorted(sources) or ['auto']}) "
            f"for query '{query[:50]}' -> {[t.name for t in final_tools]}"
        )
        return final_tools
