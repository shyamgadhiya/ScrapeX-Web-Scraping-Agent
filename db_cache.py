import os
import ssl
import json
import socket
import logging
import hashlib
import datetime
from typing import Optional, Dict, Any, List

import certifi
import truststore
from dotenv import load_dotenv

load_dotenv()

# Configure Windows SSL certificate verification
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
try:
    truststore.inject_into_ssl()
except Exception:
    pass

logger = logging.getLogger("db-cache")

# Failure phrases that indicate broken tools or apologies; never cache these!
FAILURE_PHRASES = [
    "unable to retrieve",
    "unable to access",
    "cannot access",
    "temporary connectivity issue",
    "search failed",
    "try again in about 30 seconds",
    "error during agent invocation",
    "chatgpt_ai_insights",
    "failed to fetch",
    "execution failed",
    "could not access",
]

# ---------------------------------------------------------------------------
# DNS Resilience for Indian ISPs (e.g. ACT Fibernet/Jio DNS poisoning of *.supabase.co)
# ---------------------------------------------------------------------------
_orig_getaddrinfo = socket.getaddrinfo
def _resilient_getaddrinfo(host, port, *args, **kwargs):
    if host and isinstance(host, str) and "supabase.co" in host:
        try:
            res = _orig_getaddrinfo(host, port, *args, **kwargs)
            # If resolved to ISP sinkhole IP (183.82.x.x), route to Cloudflare Anycast IP
            if res and any(r[4][0].startswith("183.82.") for r in res):
                return _orig_getaddrinfo("172.64.149.246", port, *args, **kwargs)
            return res
        except Exception:
            return _orig_getaddrinfo("172.64.149.246", port, *args, **kwargs)
    return _orig_getaddrinfo(host, port, *args, **kwargs)

socket.getaddrinfo = _resilient_getaddrinfo


def get_dynamic_ttl_hours(query: str) -> float:
    """
    Calculates dynamic TTL window based on query time sensitivity:
    - 15 minutes (0.25h) for volatile market, stock, live scores, and "today" queries.
    - 24 hours for general research, technical docs, and evergreen web content.
    """
    q_lower = query.lower()
    realtime_triggers = [
        "today", "now", "live", "current", "latest", "stock", "price",
        "gainer", "loser", "market", "nifty", "sensex", "nasdaq", "score",
        "weather", "crypto", "bitcoin", "news"
    ]
    if any(trigger in q_lower for trigger in realtime_triggers):
        return 0.25  # 15 minutes TTL for real-time data
    return 24.0      # 24 hours TTL for standard queries


def is_cacheable_response(result: str, tool_calls_count: int) -> bool:
    """
    Quality gate: Ensures answers backed by zero tool calls or containing
    failure/refusal phrases never poison the cache.
    """
    if tool_calls_count <= 0:
        logger.info("Cache rejected: Answer used 0 tools (hallucinated or fallback response).")
        return False

    res_lower = result.lower()
    for phrase in FAILURE_PHRASES:
        if phrase in res_lower:
            logger.info(f"Cache rejected: Answer contains failure indicator '{phrase}'.")
            return False

    if len(result.strip()) < 50:
        logger.info("Cache rejected: Answer too short to be a valid extraction.")
        return False

    return True


# ---------------------------------------------------------------------------
# Supabase Cache & Query Registry Manager
# ---------------------------------------------------------------------------
class SupabaseCacheManager:
    def __init__(self):
        self.client = None
        self._init_client()

    def _init_client(self):
        raw_url = os.getenv("SUPABASE_URL", "")
        key = os.getenv("SUPABASE_KEY", "")

        if not raw_url or not key:
            logger.warning("SUPABASE_URL or SUPABASE_KEY not configured. Database caching is disabled.")
            return

        clean_url = raw_url.replace("/rest/v1/", "").replace("/rest/v1", "").rstrip("/")
        try:
            from supabase import create_client
            self.client = create_client(clean_url, key)
            logger.info("Supabase Cache Manager initialized successfully.")
        except Exception as e:
            logger.error(f"Failed to initialize Supabase client: {e}")
            self.client = None

    @staticmethod
    def hash_query(query: str, preferred_sources: Optional[List[str]] = None) -> str:
        """Normalized SHA-256 hash of query (plus optional explicit sources) for O(1) cache lookup."""
        normalized = " ".join(query.strip().lower().split())
        if preferred_sources:
            src_key = ",".join(sorted({s.strip().lower() for s in preferred_sources if s}))
            normalized = f"{normalized}::sources={src_key}"
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def get_cached_result(
        self,
        query: str,
        force_refresh: bool = False,
        preferred_sources: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Looks up a verified cached response in Supabase within the dynamic TTL window.
        Bypassed if force_refresh is True or if stored result contains failure markers.
        """
        if not self.client or force_refresh:
            if force_refresh:
                logger.info(f"Force refresh requested: Bypassing cache for '{query[:40]}...'")
            return None

        ttl_hours = get_dynamic_ttl_hours(query)
        q_hash = self.hash_query(query, preferred_sources=preferred_sources)
        try:
            cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=ttl_hours)).isoformat()
            resp = (
                self.client.table("scrapex_queries")
                .select("id, query, result, selected_tools, execution_time_seconds, created_at")
                .eq("query_hash", q_hash)
                .gte("created_at", cutoff)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if resp.data and len(resp.data) > 0:
                row = resp.data[0]
                cached_text = row.get("result", "")
                
                # Check for poisoned cache row
                if any(phrase in cached_text.lower() for phrase in FAILURE_PHRASES):
                    logger.warning(f"Cache entry for '{query[:40]}...' contains failure phrase. Evicting and ignoring.")
                    return None

                logger.info(f"Cache HIT for '{query[:40]}...' (TTL: {ttl_hours}h)")
                return row

            return None
        except Exception as e:
            logger.warning(f"Cache lookup failed (non-fatal): {e}")
            return None

    def save_query(
        self,
        query: str,
        result: str,
        selected_tools: List[str],
        execution_time_seconds: float,
        tool_calls_count: int = 1,
        preferred_sources: Optional[List[str]] = None,
    ) -> bool:
        """
        Saves high-quality verified agent extractions into Supabase.
        Guarded against saving failed tool executions or tool-less responses.
        """
        if not self.client:
            return False

        if not is_cacheable_response(result, tool_calls_count):
            return False

        q_hash = self.hash_query(query, preferred_sources=preferred_sources)
        try:
            row = {
                "query": query,
                "query_hash": q_hash,
                "result": result,
                "selected_tools": selected_tools,
                "execution_time_seconds": execution_time_seconds,
                "is_cached": False,
            }
            self.client.table("scrapex_queries").insert(row).execute()
            logger.info(f"Saved verified extraction to Supabase: '{query[:40]}...' ({tool_calls_count} tools executed)")
            return True
        except Exception as e:
            logger.warning(f"Failed to save query to Supabase (non-fatal): {e}")
            return False

    def prune_old_records(self, older_than_days: int = 30) -> int:
        """Purge cache records older than N days to prevent storage quota overload."""
        if not self.client:
            return 0
        try:
            cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=older_than_days)).isoformat()
            resp = self.client.table("scrapex_queries").delete().lt("created_at", cutoff).execute()
            count = len(resp.data) if resp.data else 0
            logger.info(f"Pruned {count} records older than {older_than_days} days from Supabase.")
            return count
        except Exception as e:
            logger.warning(f"Failed to prune old records from Supabase: {e}")
            return 0

# Global Singleton
db_cache = SupabaseCacheManager()
