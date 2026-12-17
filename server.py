"""LiteLLM Admin MCP: a small MCP server for administering a LiteLLM proxy.

Runs as a sidecar next to LiteLLM and is meant to be registered as an MCP
server in LiteLLM's own MCP gateway. LiteLLM sends the credential configured
for that server (auth_type bearer_token) as `Authorization: Bearer ...`; this
server forwards it to the LiteLLM management API. It stores no credential of
its own unless LITELLM_API_KEY is set as a fallback.

Tools:
  gateway_info          version, readiness, calling identity, secret refs
  list/get/create/update/delete_resource
                        CRUD over common resources (models, keys, users, teams,
                        MCP servers, access groups, ...), hiding LiteLLM's
                        inconsistent endpoint shapes
  check_mcp_server      health and tool list of a registered MCP server
  search_api / describe_api / call_api
                        everything else, discovered from the gateway's own
                        /openapi.json

Secret references: string arguments may contain ${SECRET_NAME}. The value
comes from this container's environment (only variables starting with
SECRET_), so tokens never pass through the model. Secret values are replaced
by their reference in every response.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Callable, Literal
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

# ---------------------------------------------------------------- settings


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


BASE_URL = os.environ.get("LITELLM_BASE_URL", "http://litellm:4000").rstrip("/")
FALLBACK_KEY = os.environ.get("LITELLM_API_KEY") or None
READ_ONLY = _env_bool("ADMIN_MCP_READ_ONLY")
MAX_CHARS = int(os.environ.get("ADMIN_MCP_MAX_RESULT_CHARS", "40000"))
TIMEOUT = float(os.environ.get("ADMIN_MCP_TIMEOUT_SECONDS", "60"))
HOST = os.environ.get("ADMIN_MCP_HOST", "0.0.0.0")
PORT = int(os.environ.get("ADMIN_MCP_PORT", "8080"))
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("ADMIN_MCP_ALLOWED_HOSTS", "litellm-admin-mcp:*,localhost:*,127.0.0.1:*").split(",")
    if h.strip()
]
SECRET_PREFIX = "SECRET_"
SECRETS = {k: v for k, v in os.environ.items() if k.startswith(SECRET_PREFIX) and v}
VERSION = "1.0.0"

log = logging.getLogger("litellm-admin-mcp")
logging.basicConfig(level=os.environ.get("ADMIN_MCP_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")

# POST endpoints that only read, so they stay usable in read-only mode.
READ_ONLY_POSTS = {
    "/budget/info",
    "/tag/info",
    "/organization/info",
    "/vector_store/info",
    "/spend/calculate",
    "/mcp-rest/test/connection",
    "/mcp-rest/test/tools/list",
}

# ---------------------------------------------------------------- resources
# Each operation: (method, path template, body builder or None). The path
# template may contain {id} (URL-quoted) and a query string.
BodyFn = Callable[[str, dict], dict]
Op = tuple[str, str, BodyFn | None]


def _with(field: str) -> BodyFn:
    return lambda i, d: {**d, field: i}


def _only(field: str, as_list: bool = False) -> BodyFn:
    return lambda i, d: {field: [i] if as_list else i}


RESOURCES: dict[str, dict[str, Any]] = {
    "model": {
        "about": "Model deployments. id = model_info.id. create body: {model_name, litellm_params, model_info}.",
        "list": ("GET", "/v2/model/info", None),
        "get": ("GET", "/v1/model/info?litellm_model_id={id}", None),
        "create": ("POST", "/model/new", None),
        "update": ("PATCH", "/model/{id}/update", None),
        "delete": ("POST", "/model/delete", _only("id")),
    },
    "key": {
        "about": "Virtual keys. id = key token or hash. create returns the new key once.",
        "list": ("GET", "/key/list", None),
        "get": ("GET", "/key/info?key={id}", None),
        "create": ("POST", "/key/generate", None),
        "update": ("POST", "/key/update", _with("key")),
        "delete": ("POST", "/key/delete", _only("keys", as_list=True)),
    },
    "user": {
        "about": "Internal users. id = user_id. Roles: proxy_admin, proxy_admin_viewer, internal_user, internal_user_viewer.",
        "list": ("GET", "/user/list", None),
        "get": ("GET", "/user/info?user_id={id}", None),
        "create": ("POST", "/user/new", None),
        "update": ("POST", "/user/update", _with("user_id")),
        "delete": ("POST", "/user/delete", _only("user_ids", as_list=True)),
    },
    "team": {
        "about": "Teams. id = team_id. Members: call_api POST /team/member_add|member_update|member_delete.",
        "list": ("GET", "/team/list", None),
        "get": ("GET", "/team/info?team_id={id}", None),
        "create": ("POST", "/team/new", None),
        "update": ("POST", "/team/update", _with("team_id")),
        "delete": ("POST", "/team/delete", _only("team_ids", as_list=True)),
    },
    "organization": {
        "about": "Organizations. id = organization_id.",
        "list": ("GET", "/organization/list", None),
        "get": ("GET", "/organization/info?organization_id={id}", None),
        "create": ("POST", "/organization/new", None),
        "update": ("PATCH", "/organization/update", _with("organization_id")),
        "delete": ("DELETE", "/organization/delete", _only("organization_ids", as_list=True)),
    },
    "budget": {
        "about": "Reusable budgets. id = budget_id.",
        "list": ("GET", "/budget/list", None),
        "get": ("POST", "/budget/info", _only("budgets", as_list=True)),
        "create": ("POST", "/budget/new", None),
        "update": ("POST", "/budget/update", _with("budget_id")),
        "delete": ("POST", "/budget/delete", _only("id")),
    },
    "tag": {
        "about": "Tags for routing and spend tracking. id = tag name.",
        "list": ("GET", "/tag/list", None),
        "get": ("POST", "/tag/info", _only("names", as_list=True)),
        "create": ("POST", "/tag/new", None),
        "update": ("POST", "/tag/update", _with("name")),
        "delete": ("POST", "/tag/delete", _only("name")),
    },
    "credential": {
        "about": "Stored provider credentials. id = credential_name. Values are write-only.",
        "list": ("GET", "/credentials", None),
        "get": ("GET", "/credentials/by_name/{id}", None),
        "create": ("POST", "/credentials", None),
        "update": ("PATCH", "/credentials/{id}", None),
        "delete": ("DELETE", "/credentials/{id}", None),
    },
    "guardrail": {
        "about": "Guardrails. id = guardrail_id. create body: {guardrail: {...}}.",
        "list": ("GET", "/v2/guardrails/list", None),
        "get": ("GET", "/guardrails/{id}", None),
        "create": ("POST", "/guardrails", None),
        "update": ("PATCH", "/guardrails/{id}", None),
        "delete": ("DELETE", "/guardrails/{id}", None),
    },
    "mcp_server": {
        "about": (
            "MCP servers in LiteLLM's gateway. id = server_id. Key fields: server_name, alias, description, url, "
            "transport (http|sse), auth_type (none|bearer_token|api_key|basic|authorization|...), "
            "credentials {auth_value: '${SECRET_X}'}, static_headers, extra_headers, allowed_tools, "
            "disallowed_tools, mcp_access_groups, allow_all_keys, available_on_public_internet."
        ),
        "list": ("GET", "/v1/mcp/server", None),
        "get": ("GET", "/v1/mcp/server/{id}", None),
        "create": ("POST", "/v1/mcp/server", None),
        "update": ("PUT", "/v1/mcp/server", _with("server_id")),
        "delete": ("DELETE", "/v1/mcp/server/{id}", None),
    },
    "mcp_toolset": {
        "about": "MCP toolsets: named tool selections across servers. id = toolset_id. body: {toolset_name, description, tools}.",
        "list": ("GET", "/v1/mcp/toolset", None),
        "get": ("GET", "/v1/mcp/toolset/{id}", None),
        "create": ("POST", "/v1/mcp/toolset", None),
        "update": ("PUT", "/v1/mcp/toolset", _with("toolset_id")),
        "delete": ("DELETE", "/v1/mcp/toolset/{id}", None),
    },
    "access_group": {
        "about": (
            "Access groups bundling models, MCP servers, agents and vector stores, assigned to keys and teams. "
            "id = access_group_id. body: {access_group_name, description, access_mcp_server_ids, "
            "access_model_names, mcp_tool_permissions, assigned_key_ids, assigned_team_ids, ...}."
        ),
        "list": ("GET", "/v1/access_group", None),
        "get": ("GET", "/v1/access_group/{id}", None),
        "create": ("POST", "/v1/access_group", None),
        "update": ("PUT", "/v1/access_group/{id}", None),
        "delete": ("DELETE", "/v1/access_group/{id}", None),
    },
    "agent": {
        "about": "Agents (A2A). id = agent_id. create body requires agent_name.",
        "list": ("GET", "/v1/agents", None),
        "get": ("GET", "/v1/agents/{id}", None),
        "create": ("POST", "/v1/agents", None),
        "update": ("PATCH", "/v1/agents/{id}", None),
        "delete": ("DELETE", "/v1/agents/{id}", None),
    },
    "prompt": {
        "about": "Managed prompts. id = prompt_id. create body: {prompt_id, litellm_params, prompt_info}.",
        "list": ("GET", "/prompts/list", None),
        "get": ("GET", "/prompts/{id}", None),
        "create": ("POST", "/prompts", None),
        "update": ("PATCH", "/prompts/{id}", None),
        "delete": ("DELETE", "/prompts/{id}", None),
    },
    "search_tool": {
        "about": "Search tools. id = search_tool_id. create/update body: {search_tool: {...}}.",
        "list": ("GET", "/search_tools/list", None),
        "get": ("GET", "/search_tools/{id}", None),
        "create": ("POST", "/search_tools", None),
        "update": ("PUT", "/search_tools/{id}", None),
        "delete": ("DELETE", "/search_tools/{id}", None),
    },
}

ResourceName = Literal[
    "model", "key", "user", "team", "organization", "budget", "tag", "credential", "guardrail",
    "mcp_server", "mcp_toolset", "access_group", "agent", "prompt", "search_tool",
]
assert set(ResourceName.__args__) == set(RESOURCES)  # type: ignore[attr-defined]

# ---------------------------------------------------------------- secrets

_SECRET_REF = re.compile(r"\$\{(" + SECRET_PREFIX + r"[A-Z0-9_]+)\}")


def resolve_secrets(value: Any) -> Any:
    """Replace ${SECRET_X} references in all strings of a JSON-like value."""
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            name = m.group(1)
            if name not in SECRETS:
                raise ToolError(f"Unknown secret reference ${{{name}}}. Available: {sorted(SECRETS) or 'none'}")
            return SECRETS[name]
        return _SECRET_REF.sub(sub, value)
    if isinstance(value, dict):
        return {k: resolve_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_secrets(v) for v in value]
    return value


def scrub(text: str) -> str:
    """Replace every secret value (raw and JSON-escaped) by its reference."""
    for name, val in sorted(SECRETS.items(), key=lambda kv: -len(kv[1])):
        if len(val) < 6:
            continue
        for form in {val, json.dumps(val)[1:-1], quote(val, safe="")}:
            text = text.replace(form, "${" + name + "}")
    return text


# ---------------------------------------------------------------- HTTP


def _credential(ctx: Context) -> str:
    headers = ctx.headers or {}
    auth = headers.get("authorization") or headers.get("Authorization")
    if auth and auth.lower().startswith("bearer ") and auth[7:].strip():
        return auth[7:].strip()
    if FALLBACK_KEY:
        return FALLBACK_KEY
    raise ToolError(
        "No LiteLLM credential. Configure this MCP server in LiteLLM with auth_type bearer_token "
        "and a proxy-admin virtual key, or set LITELLM_API_KEY on the container."
    )


_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=BASE_URL, timeout=TIMEOUT)
    return _client


def _check_write(method: str, path: str) -> None:
    if READ_ONLY and method != "GET" and path.split("?")[0] not in READ_ONLY_POSTS:
        raise ToolError(f"Read-only mode: {method} {path} is not allowed.")


def _format(data: Any, max_chars: int) -> str:
    text = data if isinstance(data, str) else json.dumps(data, indent=1, ensure_ascii=False, default=str)
    text = scrub(text)
    if len(text) > max_chars:
        omitted = len(text) - max_chars
        text = text[:max_chars] + (
            f"\n... [truncated {omitted} chars. Narrow the query (filters, page/size), or raise max_chars.]"
        )
    return text


async def request(
    ctx: Context,
    method: str,
    path: str,
    query: dict | None = None,
    body: Any = None,
    max_chars: int = MAX_CHARS,
) -> str:
    method = method.upper()
    if not path.startswith("/"):
        path = "/" + path
    _check_write(method, path)
    query = resolve_secrets(query) if query else None
    body = resolve_secrets(body) if body is not None else None
    started = time.monotonic()
    try:
        resp = await _http().request(
            method,
            path,
            params={k: v for k, v in (query or {}).items() if v is not None} or None,
            json=body,
            headers={"Authorization": f"Bearer {_credential(ctx)}"},
        )
    except httpx.HTTPError as e:
        raise ToolError(f"{method} {path} failed: {type(e).__name__}: {e}") from e
    log.info("%s %s -> %s (%.0f ms)", method, path.split("?")[0], resp.status_code, (time.monotonic() - started) * 1000)
    try:
        data: Any = resp.json()
    except ValueError:
        data = resp.text
    if resp.status_code >= 400:
        raise ToolError(f"HTTP {resp.status_code} from {method} {path}: {_format(data, 4000)}")
    return _format(data, max_chars)


def _resolve_op(resource: str, op: str, id: str | None = None, data: dict | None = None) -> tuple[str, str, Any]:
    spec = RESOURCES.get(resource)
    if spec is None:
        raise ToolError(f"Unknown resource {resource!r}. Known: {', '.join(RESOURCES)}")
    method, path, body_fn = spec[op]
    if "{id}" in path:
        if not id:
            raise ToolError(f"{op} {resource} needs an id.")
        path = path.replace("{id}", quote(str(id), safe=""))
    if body_fn is not None:
        body = body_fn(str(id), data or {})
    else:
        body = data if op in ("create", "update") else None
    return method, path, body


# ---------------------------------------------------------------- OpenAPI

_openapi: dict | None = None
_openapi_at = 0.0


async def _spec(ctx: Context) -> dict:
    global _openapi, _openapi_at
    key = _credential(ctx)  # every tool needs a caller credential, even when the spec is cached
    if _openapi is None or time.monotonic() - _openapi_at > 600:
        resp = await _http().get("/openapi.json", headers={"Authorization": f"Bearer {key}"})
        resp.raise_for_status()
        _openapi, _openapi_at = resp.json(), time.monotonic()
    return _openapi


def _deref(spec: dict, node: Any, depth: int = 0, seen: frozenset = frozenset()) -> Any:
    """Inline $refs (bounded), drop noise, so a schema fits in a tool result."""
    if isinstance(node, list):
        return [_deref(spec, n, depth, seen) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].split("/")[-1]
        if name in seen or depth > 5:
            return {"$ref": name}
        target = spec.get("components", {}).get("schemas", {}).get(name, {})
        return _deref(spec, target, depth + 1, seen | {name})
    out = {}
    for k, v in node.items():
        if k in ("title", "examples", "example"):
            continue
        if k == "description" and isinstance(v, str) and len(v) > 300:
            v = v[:300] + "..."
        out[k] = _deref(spec, v, depth, seen)
    return out


# ---------------------------------------------------------------- server

INSTRUCTIONS = """Administer the LiteLLM proxy (models, keys, users, teams, budgets, MCP servers, access groups, \
guardrails, spend). Prefer the *_resource tools for the listed resource types; use search_api, describe_api and \
call_api for anything else (spend logs, team members, settings, health, ...). Write secrets only as ${SECRET_NAME} \
references (see gateway_info); never ask the user to paste tokens. Writes take effect immediately: read the object \
first and confirm destructive changes with the user."""

mcp = MCPServer(name="litellm-admin", version=VERSION, instructions=INSTRUCTIONS)

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

RESOURCE_HELP = "Resources: " + "; ".join(f"{k}: {v['about']}" for k, v in RESOURCES.items())


@mcp.tool(annotations=READ)
async def gateway_info(ctx: Context) -> str:
    """Gateway version and readiness, the calling identity, and the ${SECRET_*} references available for writes."""
    spec = await _spec(ctx)
    out: dict[str, Any] = {
        "gateway": BASE_URL,
        "litellm_version": spec.get("info", {}).get("version"),
        "admin_mcp_version": VERSION,
        "read_only": READ_ONLY,
        "secret_refs": sorted("${" + k + "}" for k in SECRETS),
    }
    for label, path in (("readiness", "/health/readiness"), ("caller", "/key/info")):
        try:
            out[label] = json.loads(scrub(await request(ctx, "GET", path, max_chars=10**9)))
        except (ToolError, ValueError) as e:
            out[label] = f"unavailable: {e}"
    caller = out.get("caller")
    if isinstance(caller, dict) and isinstance(caller.get("info"), dict):
        info = caller["info"]
        out["caller"] = {k: info.get(k) for k in ("key_alias", "key_name", "user_id", "team_id", "models", "metadata")}
    return _format(out, MAX_CHARS)


@mcp.tool(annotations=READ, description=f"List objects of a resource type. Optional query params (filters, page, size) are passed through. {RESOURCE_HELP}")
async def list_resources(
    resource: ResourceName, ctx: Context, query: dict[str, Any] | None = None, max_chars: int = MAX_CHARS
) -> str:
    method, path, _ = _resolve_op(resource, "list")
    return await request(ctx, method, path, query=query, max_chars=max_chars)


@mcp.tool(annotations=READ)
async def get_resource(resource: ResourceName, id: str, ctx: Context, max_chars: int = MAX_CHARS) -> str:
    """Get one object by id (see list_resources for what id means per resource)."""
    method, path, body = _resolve_op(resource, "get", id)
    return await request(ctx, method, path, body=body, max_chars=max_chars)


@mcp.tool(annotations=READ)
async def check_mcp_server(server_id: str, ctx: Context) -> str:
    """Health of a registered MCP server and the tools LiteLLM sees on it (for verifying a new or migrated server)."""
    health = await request(ctx, "GET", "/v1/mcp/server/health", query={"server_ids": server_id})
    try:
        tools = await request(ctx, "GET", "/mcp-rest/tools/list", query={"server_id": server_id})
    except ToolError as e:
        tools = str(e)
    return f"health:\n{health}\n\ntools:\n{tools}"


@mcp.tool(annotations=READ)
async def search_api(query: str, ctx: Context, limit: int = 40) -> str:
    """Search the gateway's management API (from its live /openapi.json) by words in path, summary or tag.
    Returns 'METHOD path - summary [tag]' lines; use describe_api for parameters and body schema."""
    spec = await _spec(ctx)
    words = [w for w in query.lower().split() if w]
    hits = []
    for path, ops in spec.get("paths", {}).items():
        for method, op in ops.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            tag = (op.get("tags") or [""])[0]
            hay = f"{path} {op.get('summary', '')} {tag} {op.get('operationId', '')}".lower()
            if all(w in hay for w in words):
                hits.append(f"{method.upper()} {path} - {op.get('summary', '')} [{tag}]")
    if not hits:
        return f"No endpoint matches {query!r}. Try fewer or other words."
    more = f"\n... {len(hits) - limit} more, refine the query." if len(hits) > limit else ""
    return "\n".join(hits[:limit]) + more


@mcp.tool(annotations=READ)
async def describe_api(method: str, path: str, ctx: Context, max_chars: int = 20000) -> str:
    """Parameters and request body schema of one management endpoint (path exactly as search_api shows it)."""
    spec = await _spec(ctx)
    op = spec.get("paths", {}).get(path, {}).get(method.lower())
    if op is None:
        raise ToolError(f"No such endpoint: {method.upper()} {path}. Use search_api.")
    params = [
        {k: p.get(k) for k in ("name", "in", "required", "schema", "description") if p.get(k) is not None}
        for p in op.get("parameters", [])
        if p.get("in") != "header"
    ]
    body = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
    out = {
        "endpoint": f"{method.upper()} {path}",
        "summary": op.get("summary"),
        "description": (op.get("description") or "")[:1500],
        "parameters": _deref(spec, params),
        "body": _deref(spec, body) if body else None,
    }
    return _format(out, max_chars)


if not READ_ONLY:

    @mcp.tool(annotations=WRITE)
    async def create_resource(resource: ResourceName, data: dict[str, Any], ctx: Context) -> str:
        """Create an object. `data` is the request body (see list_resources for the fields per resource,
        describe_api for the full schema). Secrets as ${SECRET_NAME}."""
        method, path, body = _resolve_op(resource, "create", None, data)
        return await request(ctx, method, path, body=body)

    @mcp.tool(annotations=WRITE)
    async def update_resource(resource: ResourceName, id: str, data: dict[str, Any], ctx: Context) -> str:
        """Update an object by id. `data` holds only the fields to change; the id field is added for you."""
        method, path, body = _resolve_op(resource, "update", id, data)
        return await request(ctx, method, path, body=body)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_resource(resource: ResourceName, id: str, ctx: Context) -> str:
        """Delete an object by id. Irreversible: confirm with the user first."""
        method, path, body = _resolve_op(resource, "delete", id)
        return await request(ctx, method, path, body=body)


@mcp.tool(annotations=DESTRUCTIVE if not READ_ONLY else READ)
async def call_api(
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
    path: str,
    ctx: Context,
    query: dict[str, Any] | None = None,
    body: Any = None,
    max_chars: int = MAX_CHARS,
) -> str:
    """Call any LiteLLM management endpoint (find it with search_api, check it with describe_api).
    Secrets as ${SECRET_NAME}. Non-GET calls change the gateway: confirm destructive ones with the user."""
    return await request(ctx, method, path, query=query, body=body, max_chars=max_chars)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "version": VERSION, "read_only": READ_ONLY, "secrets": len(SECRETS)})


def main() -> None:
    log.info(
        "litellm-admin-mcp %s on %s:%s -> %s (read_only=%s, secrets=%d, fallback_key=%s)",
        VERSION, HOST, PORT, BASE_URL, READ_ONLY, len(SECRETS), bool(FALLBACK_KEY),
    )
    mcp.run(
        "streamable-http",
        host=HOST,
        port=PORT,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection="*" not in ALLOWED_HOSTS,
            allowed_hosts=ALLOWED_HOSTS,
            allowed_origins=[],
        ),
    )


if __name__ == "__main__":
    main()
