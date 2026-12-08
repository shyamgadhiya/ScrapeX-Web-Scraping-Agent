import os
import sys
import json
import asyncio
import logging
import urllib.parse
from typing import Any, Dict, List, Optional, Type
from dotenv import load_dotenv
from pydantic import BaseModel, Field, create_model
import jsonschema

from langchain_core.tools import BaseTool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from input_guardrails import validate_safe_url

# Load variables from .env
load_dotenv()

logger = logging.getLogger("mcp-tools")
MAX_TOOL_OUTPUT_CHARS = 8000  # Token safety limit while retaining page body after site headers


def _resolve_json_type(prop_attrs: dict) -> Any:
    """Maps JSON Schema property attributes to clean Python/Pydantic types."""
    schema_type = prop_attrs.get("type", "string")
    if schema_type == "string":
        return str
    if schema_type == "integer":
        return int
    if schema_type == "number":
        return float
    if schema_type == "boolean":
        return bool
    if schema_type == "object":
        return Dict[str, Any]
    if schema_type == "array":
        items = prop_attrs.get("items", {})
        if isinstance(items, dict) and items.get("type") == "string":
            return List[str]
        # Avoid List[NestedModel] ($defs/$ref fails Gemini schema validation) and accept dict/str coercion in _normalize_and_validate
        return List[Any]
    return Any


def build_pydantic_schema(tool_name: str, input_schema: dict) -> Type[BaseModel]:
    """Builds a Pydantic args schema strictly matching the MCP tool's JSON schema."""
    properties = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    required_fields = input_schema.get("required", []) if isinstance(input_schema, dict) else []

    field_definitions = {}
    for prop_name, prop_attrs in properties.items():
        if not isinstance(prop_attrs, dict):
            continue
        prop_type = _resolve_json_type(prop_attrs)
        prop_desc = (prop_attrs.get("description", "") or "").strip()
        if prop_attrs.get("type") == "array" and isinstance(prop_attrs.get("items"), dict):
            item_obj = prop_attrs["items"]
            if item_obj.get("type") == "object" and item_obj.get("properties"):
                keys = list(item_obj["properties"].keys())
                req = item_obj.get("required", [])
                prop_desc = f"{prop_desc} Array of objects with keys {keys} (required: {req}).".strip()
        if "enum" in prop_attrs and isinstance(prop_attrs["enum"], list):
            enum_str = ", ".join(map(str, prop_attrs["enum"]))
            prop_desc = f"{prop_desc} Allowed values: [{enum_str}]".strip()
        prop_desc = prop_desc[:240]

        if prop_name in required_fields:
            default_val = ...
        else:
            default_val = prop_attrs.get("default", None)

        field_definitions[prop_name] = (
            prop_type,
            Field(default=default_val, description=prop_desc)
        )

    model_name = "".join(part.capitalize() for part in tool_name.replace("-", "_").split("_")) + "Input"
    # Zero-arg tools (e.g. scraping_browser_get_text) legitimately have empty properties;
    # never invent synthetic fields that fail MCP `additionalProperties: false`.
    return create_model(model_name, **field_definitions)


class MCPToolWrapper(BaseTool):
    name: str
    description: str
    session: Any
    args_schema: Type[BaseModel]
    raw_schema: dict
    budget: Optional[Dict[str, Any]] = Field(default=None, exclude=True)

    def _run(self, *args, **kwargs):
        raise NotImplementedError("Use async execution for MCP tools.")

    def _normalize_and_validate(self, kwargs: Dict[str, Any]) -> tuple[Dict[str, Any], Optional[str]]:
        """Normalizes common arg aliases and validates against the MCP JSON schema before calling MCP."""
        clean_args = {k: v for k, v in kwargs.items() if v is not None}
        raw_schema = self.raw_schema if isinstance(self.raw_schema, dict) else {}
        properties = raw_schema.get("properties", {}) or {}
        required_props = raw_schema.get("required", []) or []

        # Auto-map query/url aliases only when target property exists in schema
        if "query" in properties and "query" not in clean_args:
            for alt in ["input", "search", "q"]:
                if alt in clean_args:
                    clean_args["query"] = clean_args.pop(alt)
                    break

        if "url" in properties and "url" not in clean_args:
            for alt in ["input", "query", "link"]:
                if alt in clean_args and str(clean_args[alt]).startswith(("http://", "https://")):
                    clean_args["url"] = clean_args.pop(alt)
                    break

        if self.name == "search_engine_batch" and isinstance(clean_args.get("queries"), list):
            clean_args["queries"] = [
                {"query": item.strip()} if isinstance(item, str) else item
                for item in clean_args["queries"]
            ]

        # Strip unknown keys if schema forbids additionalProperties and properties are declared
        if raw_schema.get("additionalProperties") is False:
            clean_args = {k: v for k, v in clean_args.items() if k in properties}

        # Pre-flight URL format & SSRF validation
        if "url" in clean_args:
            url_err = validate_safe_url(str(clean_args["url"]))
            if url_err:
                return clean_args, f"Schema Validation Error on '{self.name}': {url_err}"
        if "urls" in clean_args and isinstance(clean_args["urls"], list):
            for u in clean_args["urls"]:
                url_err = validate_safe_url(str(u))
                if url_err:
                    return clean_args, f"Schema Validation Error on '{self.name}': {url_err}"

        # Pre-flight JSON Schema validation (required fields, types, enums, min/max bounds)
        if raw_schema:
            try:
                jsonschema.validate(instance=clean_args, schema=raw_schema)
            except jsonschema.ValidationError as err:
                return clean_args, (
                    f"Schema Validation Error on '{self.name}': {err.message}. "
                    f"Required fields: {required_props}. Allowed parameters: {list(properties.keys())}."
                )

        # Proactively use Bing for site: queries when engine is omitted
        if self.name == "search_engine" and "query" in clean_args:
            if "site:" in str(clean_args["query"]).lower() and "engine" not in clean_args:
                clean_args["engine"] = "bing"

        return clean_args, None

    def _record_failure(self, call_sig: str):
        if self.budget is not None:
            self.budget.setdefault("failed_calls", set()).add(call_sig)

    async def _arun(self, **kwargs) -> Any:
        clean_args, validation_error = self._normalize_and_validate(kwargs)
        call_sig = f"{self.name}:{json.dumps(clean_args, sort_keys=True, default=str)}"

        # Circuit breaker: block repeating the exact same failing call
        if self.budget is not None:
            if call_sig in self.budget.get("failed_calls", set()):
                return (
                    f"Circuit Breaker on '{self.name}': Identical parameters already failed in this query. "
                    f"Do NOT repeat this call; try a different tool/argument or answer with gathered data."
                )
            if self.budget.get("calls", 0) >= self.budget.get("max_calls", 5):
                return (
                    "Tool Limit Reached: Maximum tool calls per query exceeded. "
                    "Stop calling tools and synthesize your final answer now."
                )
            self.budget["calls"] = self.budget.get("calls", 0) + 1

        if validation_error:
            logger.warning(validation_error)
            self._record_failure(call_sig)
            return validation_error

        tool_timeout = (
            25.0
            if self.name == "search_engine"
            else (45.0 if self.name in ("search_engine_batch", "scrape_batch") else 35.0)
        )
        try:
            result = await asyncio.wait_for(
                self.session.call_tool(self.name, arguments=clean_args),
                timeout=tool_timeout,
            )
            is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
            texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
            full_output = "\n".join(texts) if texts else str(result.content)
        except Exception as e:
            is_error = True
            full_output = f"Tool Execution Error on '{self.name}': {str(e) or type(e).__name__}"

        # Resilient Fallback for search_engine when Bright Data SERP fails, times out, or is denylisted
        if self.name == "search_engine" and (
            is_error or "search failed" in full_output.lower() or "not json" in full_output.lower() or not full_output.strip()
        ):
            q_text = clean_args.get("query", "")
            logger.warning(f"Bright Data SERP failed/timed out on '{q_text[:40]}...'. Executing web_fetch search fallback...")
            try:
                encoded_q = urllib.parse.quote_plus(q_text)
                ddg_url = f"https://html.duckduckgo.com/html/?q={encoded_q}"
                fb_result = await asyncio.wait_for(
                    self.session.call_tool("web_fetch", arguments={"url": ddg_url}),
                    timeout=12.0,
                )
                fb_err = bool(getattr(fb_result, "is_error", False) or getattr(fb_result, "isError", False))
                fb_texts = [c.text for c in fb_result.content if getattr(c, "type", "") == "text"]
                fb_output = "\n".join(fb_texts) if fb_texts else str(fb_result.content)
                if not fb_err and fb_output and "search failed" not in fb_output.lower():
                    is_error = False
                    full_output = f"[Live Web Search Results for '{q_text}']:\n" + fb_output
            except Exception as fb_err:
                logger.error(f"Search fallback error: {type(fb_err).__name__}: {fb_err}")

        if is_error or "MCP error" in full_output:
            self._record_failure(call_sig)

        if len(full_output) > MAX_TOOL_OUTPUT_CHARS:
            return full_output[:MAX_TOOL_OUTPUT_CHARS] + f"\n\n... [TRUNCATED to {MAX_TOOL_OUTPUT_CHARS} chars] ..."

        return full_output


class BrightDataMCPManager:
    def __init__(self):
        self.session = None
        self.stdio_ctx = None
        self.session_ctx = None
        self._err_file = None

    async def connect_and_get_all_tools(self) -> List[BaseTool]:
        token = os.getenv("BRIGHT_DATA_API_TOKEN", "")
        if not token:
            raise ValueError(
                "BRIGHT_DATA_API_TOKEN is missing or empty! "
                "Ensure it is set in your .env file or system environment."
            )

        # Clone current environment to ensure PATH, SYSTEMROOT, and Node locations are preserved
        env = dict(os.environ)
        env["API_TOKEN"] = token
        for zone_var in ("WEB_UNLOCKER_ZONE", "BROWSER_ZONE", "SERP_ZONE"):
            if os.getenv(zone_var):
                env[zone_var] = os.getenv(zone_var)

        command = "npx.cmd" if os.name == "nt" else "npx"
        server_params = StdioServerParameters(
            command=command,
            args=["-y", "@brightdata/mcp"],
            env=env
        )

        # Write stderr to a persistent log file so errors are never lost
        self._err_file = open("mcp_stderr.log", "a", encoding="utf-8")

        self.stdio_ctx = stdio_client(server_params, errlog=self._err_file)
        read_stream, write_stream = await self.stdio_ctx.__aenter__()

        self.session_ctx = ClientSession(read_stream, write_stream)
        self.session = await self.session_ctx.__aenter__()
        await self.session.initialize()

        tools_resp = await self.session.list_tools()
        raw_tools = tools_resp.tools

        lc_tools = []
        for tool in raw_tools:
            safe_name = tool.name.replace("-", "_")
            # Support both MCP Python SDK v2 (`input_schema`) and v1 (`inputSchema`)
            raw_schema = getattr(tool, "input_schema", None)
            if not raw_schema:
                raw_schema = getattr(tool, "inputSchema", None) or {}
            input_schema = dict(raw_schema) if not isinstance(raw_schema, dict) else raw_schema

            schema_model = build_pydantic_schema(safe_name, input_schema)
            clean_desc = (tool.description or f"Tool: {tool.name}")[:250].strip()

            lc_tools.append(
                MCPToolWrapper(
                    name=safe_name,
                    description=clean_desc,
                    args_schema=schema_model,
                    raw_schema=input_schema,
                    session=self.session
                )
            )

        logger.info(f"Successfully converted {len(lc_tools)} MCP tools.")
        return lc_tools

    async def close(self):
        try:
            if self.session_ctx:
                await self.session_ctx.__aexit__(None, None, None)
        except Exception:
            pass
        try:
            if self.stdio_ctx:
                await self.stdio_ctx.__aexit__(None, None, None)
        except Exception:
            pass
        if self._err_file and not self._err_file.closed:
            self._err_file.close()
