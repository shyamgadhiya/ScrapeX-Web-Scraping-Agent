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

# Configure Windows SSL certificate verification
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
try:
    truststore.inject_into_ssl()
except Exception:
    pass

logger = logging.getLogger("db-cache")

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
    def hash_query(query: str) -> str:
        """Normalized SHA-256 hash of query for O(1) cache lookup."""
        normalized = " ".join(query.strip().lower().split())
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def get_cached_result(self, query: str, ttl_hours: int = 24) -> Optional[Dict[str, Any]]:
        """
        Look up an exact-match query in Supabase cache within the given TTL.
        Returns cached dict if found, else None.
        """
        if not self.client:
            return None

        q_hash = self.hash_query(query)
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
                logger.info(f"Cache HIT for query: '{query[:40]}...'")
                return resp.data[0]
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
        is_cached: bool = False
    ) -> bool:
        """
        Save executed query and response into Supabase for audit logs and future cache hits.
        """
        if not self.client:
            return False

        q_hash = self.hash_query(query)
        try:
            row = {
                "query": query,
                "query_hash": q_hash,
                "result": result,
                "selected_tools": selected_tools,
                "execution_time_seconds": execution_time_seconds,
                "is_cached": is_cached,
            }
            self.client.table("scrapex_queries").insert(row).execute()
            logger.info(f"Logged query to Supabase: '{query[:40]}...'")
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
