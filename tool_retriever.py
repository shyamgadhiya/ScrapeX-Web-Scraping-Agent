import numpy as np
import logging
from typing import List, Dict, Any
from langchain_core.tools import BaseTool
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

logger = logging.getLogger("tool-retriever")

# Tools that trigger schema/enum traps, third-party LLM conflicts, or require multi-step state
EXCLUDED_TOOLS = {
    "chatgpt_ai_insights",        # Redundant & conflicts with primary Gemini/Groq LLM
    "ask_brightdata_assistant",   # Account support bot, not a scraping tool
    "session_stats",              # Account telemetry
    "list_dataset_fields",
    "search_dataset",
    "refresh_scrapers",
    "get_scraper_progress",
    "scraping_browser_go_back",
    "scraping_browser_go_forward",
    "scraping_browser_scroll",
    "scraping_browser_scroll_to_ref",
    "scraping_browser_click_ref",
    "scraping_browser_type_ref",
    "scraping_browser_wait_for_ref",
    "scraping_browser_network_requests"
}

# Synthetic intent keywords to boost cosine similarity
INTENT_BOOSTS = {
    "search_engine": "search Google Bing web results find products find news prices lookup articles reddit forums query information stock market top gainers tickers",
    "web_fetch": "scrape read webpage URL article content full text product details reddit comments forum threads table data markdown html",
    "search_engine_batch": "run multiple parallel search queries on Google Bing at once",
    "scrape_batch": "scrape multiple URLs web pages in parallel at once",
    "business_search": "linkedin executives employees founders company profile people staff directory job titles organization",
    "scraping_browser_navigate": "open dynamic javascript single page application SPA interactive website render DOM bypass protection",
    "scraping_browser_get_text": "read rendered text from active browser session dynamic content",
    "scraping_browser_snapshot": "inspect DOM elements interactive controls on dynamic page",
    "search_scrapers": "find pre-built scraper for amazon linkedin instagram reviews datasets crawlers",
}

class SemanticToolRetriever:
    """
    Lightweight, high-speed semantic tool retriever.
    Uses TF-IDF vectorization with intent keyword boosting to select the top-k
    most relevant tools for any given query with sub-millisecond latency and
    negligible RAM footprint (< 15 MB), preventing OOM kills on cloud instances.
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

    def get_relevant_tools(self, query: str, top_k: int = 3) -> List[BaseTool]:
        if not self.tools or self.corpus_vectors is None:
            return []

        query_vec = self.tfidf.transform([query])
        sim_scores = cosine_similarity(query_vec, self.corpus_vectors)[0]
        top_indices = np.argsort(sim_scores)[::-1][:min(top_k, len(self.tools))]

        selected_tools = []
        logger.info(f"Semantic Tool Retrieval for query: '{query}'")
        for idx in top_indices:
            tool = self.tools[idx]
            selected_tools.append(tool)
            logger.info(f"   Selected: {tool.name} (Similarity: {sim_scores[idx]:.3f})")

        # Ensure search_engine and web_fetch form the core dual capability:
        # search_engine discovers URLs, web_fetch extracts full page content.
        tool_names = [t.name for t in selected_tools]
        if "search_engine" not in tool_names:
            search_tool = next((t for t in self.tools if t.name == "search_engine"), None)
            if search_tool:
                selected_tools[0] = search_tool

        if "web_fetch" not in tool_names and len(selected_tools) >= 2:
            fetch_tool = next((t for t in self.tools if t.name == "web_fetch"), None)
            if fetch_tool:
                selected_tools[1] = fetch_tool

        # If user explicitly provides a URL, prioritize web_fetch at index 0
        if ("http://" in query.lower() or "https://" in query.lower()) and any(t.name == "web_fetch" for t in self.tools):
            fetch_tool = next((t for t in self.tools if t.name == "web_fetch"), None)
            if fetch_tool and fetch_tool in selected_tools:
                selected_tools.remove(fetch_tool)
                selected_tools.insert(0, fetch_tool)

        return selected_tools
