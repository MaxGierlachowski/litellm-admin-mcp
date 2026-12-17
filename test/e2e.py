"""End-to-end test against the local stack in compose.yml (test credentials only).

Flow: create a proxy-admin service user and key, register the sidecar in
LiteLLM's MCP gateway with that key, then drive the admin tools through the
gateway (/mcp/litellm_admin) with the master key, and check access control
for a restricted internal user.
"""

import asyncio
import json
import sys
import time

import httpx
import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

GW = "http://litellm:4000"
MASTER = "sk-local-master-test"
H = {"Authorization": f"Bearer {MASTER}"}
failures = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        failures.append(msg)


def api(method, path, **kw):
    r = httpx.request(method, GW + path, headers=kw.pop("headers", H), timeout=60, **kw)
    if r.status_code >= 400:
        print(f"  {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r


async def mcp_session(url, key):
    client = create_mcp_http_client(headers={"Authorization": f"Bearer {key}"})
    return client, streamable_http_client(url, http_client=client)


async def with_mcp(url, key, fn):
    async with create_mcp_http_client(headers={"Authorization": f"Bearer {key}"}) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                return await fn(s)


def text(res):
    return "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")


async def main():
    for _ in range(120):
        try:
            if httpx.get(GW + "/health/readiness", timeout=5).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(2)
    print("gateway ready")

    # 1. proxy-admin service user + key for the sidecar
    r = api("POST", "/user/new", json={"user_id": "svc-admin-mcp", "user_role": "proxy_admin", "key_alias": "admin-mcp"})
    admin_key = r.json().get("key")
    check(bool(admin_key), "created proxy_admin service user and key")

    # 2. register the sidecar in LiteLLM's MCP gateway
    r = api("POST", "/v1/mcp/server", json={
        "server_name": "litellm_admin",
        "description": "LiteLLM administration",
        "url": "http://litellm-admin-mcp:8080/mcp",
        "transport": "http",
        "auth_type": "bearer_token",
        "credentials": {"auth_value": admin_key},
    })
    check(r.status_code < 300, "registered litellm_admin MCP server")
    admin_server = r.json()
    check(admin_key not in json.dumps(api("GET", f"/v1/mcp/server/{admin_server['server_id']}").json()),
          "auth_value not echoed by GET /v1/mcp/server/{id}")

    # 3. drive the admin tools through the gateway
    async def flow(s):
        tools = sorted(t.name for t in (await s.list_tools()).tools)
        print("  tools:", tools)
        check(len(tools) == 10, f"10 tools through the gateway (got {len(tools)})")
        name = lambda n: next(t for t in tools if t.endswith(n))
        info = text(await s.call_tool(name("gateway_info"), {}))
        check('"litellm_version": "1.113.5"' in info, "gateway_info reports version")
        check("svc-admin-mcp" in info, "gateway_info caller is the service user (bearer forwarded)")
        check("${SECRET_DEMO_TOKEN}" in info, "gateway_info lists secret refs")

        res = await s.call_tool(name("create_resource"), {"resource": "mcp_server", "data": {
            "server_name": "demo_upstream", "url": "http://litellm-admin-mcp:8080/mcp", "transport": "http",
            "auth_type": "bearer_token", "credentials": {"auth_value": "${SECRET_DEMO_TOKEN}"},
            "description": "demo", "static_headers": {"X-Demo": "${SECRET_DEMO_TOKEN}"}}})
        out = text(res)
        check(not res.is_error, "create_resource mcp_server with secret refs")
        check("demo-secret-value" not in out, "secret value scrubbed from create response")
        demo = json.loads(out)
        sid = demo["server_id"]

        res = await s.call_tool(name("update_resource"), {"resource": "mcp_server", "id": sid,
                                                           "data": {"description": "demo updated"}})
        check(not res.is_error and "demo updated" in text(res), "update_resource mcp_server")
        got = text(await s.call_tool(name("get_resource"), {"resource": "mcp_server", "id": sid}))
        check("demo updated" in got and "demo-secret-value" not in got, "get_resource mcp_server")
        lst = text(await s.call_tool(name("list_resources"), {"resource": "mcp_server"}))
        check("demo_upstream" in lst and "litellm_admin" in lst, "list_resources mcp_server")
        chk = await s.call_tool(name("check_mcp_server"), {"server_id": sid})
        print("  check_mcp_server:", text(chk)[:300].replace("\n", " "))
        check(not chk.is_error, "check_mcp_server runs")

        r2 = await s.call_tool(name("create_resource"), {"resource": "access_group", "data": {
            "access_group_name": "demo-group", "access_mcp_server_ids": [sid]}})
        check(not r2.is_error, "create_resource access_group")
        ag = json.loads(text(r2))
        agid = ag.get("access_group_id") or ag.get("id")
        r3 = await s.call_tool(name("create_resource"), {"resource": "team", "data": {"team_alias": "demo-team"}})
        check(not r3.is_error, "create_resource team")
        r4 = await s.call_tool(name("list_resources"), {"resource": "key", "query": {"size": 5}})
        check(not r4.is_error, "list_resources key with query")

        hits = text(await s.call_tool(name("search_api"), {"query": "team member"}))
        check("/team/member_add" in hits, "search_api finds team member endpoints")
        desc = text(await s.call_tool(name("describe_api"), {"method": "POST", "path": "/team/member_add"}))
        check('"team_id"' in desc, "describe_api resolves body schema")
        call = await s.call_tool(name("call_api"), {"method": "GET", "path": "/health/readiness"})
        check(not call.is_error, "call_api GET")
        bad = await s.call_tool(name("call_api"), {"method": "POST", "path": "/v1/mcp/server",
                                                   "body": {"credentials": {"auth_value": "${SECRET_NOPE}"}}})
        check(bad.is_error and "Unknown secret reference" in text(bad), "unknown secret ref rejected")
        return sid, agid

    sid, agid = await with_mcp(f"{GW}/mcp/litellm_admin", MASTER, flow)

    # 4. access control: restricted internal user sees only demo_upstream
    r = api("POST", "/user/new", json={"user_id": "restricted-user", "user_role": "internal_user",
                                       "object_permission": {"mcp_servers": [sid]}})
    rkey = r.json().get("key")
    check(bool(rkey), "created restricted internal_user")

    async def visible(s):
        return sorted(t.name for t in (await s.list_tools()).tools)

    try:
        names = await with_mcp(f"{GW}/mcp", rkey, visible)
    except Exception as e:  # noqa: BLE001
        names = [f"error: {e!r}"]
    print("  restricted user /mcp tools:", names[:12])
    check(not any(n.startswith("litellm_admin") for n in names), "restricted user cannot see litellm_admin tools")
    check(any(n.startswith("demo_upstream") for n in names), "restricted user sees demo_upstream tools")

    # 5. default-open check: a fresh key with no MCP permissions at all
    plain = api("POST", "/key/generate", json={"key_alias": "plain"}).json().get("key")
    try:
        names = await with_mcp(f"{GW}/mcp", plain, visible)
    except Exception as e:  # noqa: BLE001
        names = [f"error: {e!r}"]
    print("  plain key /mcp tools:", names[:12])
    check(not any(n.startswith("litellm_admin") for n in names), "plain key without MCP permissions cannot see litellm_admin")

    # 6. sidecar rejects calls without a credential (direct, not via gateway)
    async def direct(s):
        return await s.call_tool("gateway_info", {})
    async with create_mcp_http_client(headers={"Host": "litellm-admin-mcp:8080"}) as client:
        async with streamable_http_client("http://litellm-admin-mcp:8080/mcp", http_client=client) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool("gateway_info", {})
    check(res.is_error and "No LiteLLM credential" in text(res), "sidecar without bearer refuses")

    # 7. OAuth dynamic client registration with claude.ai callback
    r = httpx.post(GW + "/register", json={"client_name": "claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                                           "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                                           "token_endpoint_auth_method": "none"}, timeout=30)
    print("  /register:", r.status_code, r.text[:300])
    check(r.status_code < 300, "DCR accepts claude.ai redirect")
    r = httpx.get(GW + "/.well-known/oauth-protected-resource/mcp/demo_upstream", timeout=30)
    print("  protected-resource demo_upstream:", r.status_code, r.text[:300])
    r = httpx.post(GW + "/mcp/demo_upstream", json={}, timeout=30)
    print("  unauthenticated /mcp/demo_upstream:", r.status_code, r.headers.get("www-authenticate"))

    print("\nFAILURES:" if failures else "\nALL PASSED", *failures, sep="\n  ")
    sys.exit(1 if failures else 0)


asyncio.run(main())
