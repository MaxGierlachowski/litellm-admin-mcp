# LiteLLM Admin MCP

A small MCP server for administering a [LiteLLM](https://github.com/BerriAI/litellm) proxy: models, keys, users,
teams, budgets, **MCP servers, toolsets and access groups**, guardrails, spend and the rest of the management API.

It is one Python file (`server.py`, built on `mcp==2.3.0` and `httpx`) and is meant to run as a sidecar next to
LiteLLM and be exposed **through LiteLLM's own MCP gateway**. That way the client (for example a claude.ai
connector) signs in with LiteLLM's OAuth, and LiteLLM's per-user MCP permissions decide who can reach it.

Tested against LiteLLM v1.113.5. No LiteLLM Enterprise license is needed.

## Tools

| Tool | What it does |
| --- | --- |
| `gateway_info` | LiteLLM version, readiness, the calling identity, available `${SECRET_*}` references |
| `list_resources`, `get_resource` | Read model, key, user, team, organization, budget, tag, credential, guardrail, mcp_server, mcp_toolset, access_group, agent, prompt, search_tool |
| `create_resource`, `update_resource`, `delete_resource` | Write the same resources (not registered in read-only mode) |
| `check_mcp_server` | Health and tool list of an MCP server registered in LiteLLM |
| `search_api`, `describe_api`, `call_api` | Everything else, discovered from the gateway's live `/openapi.json` |

The resource tools hide LiteLLM's inconsistent endpoint shapes (POST vs PATCH vs PUT updates, ids in the path,
query or body). Tool annotations mark reads, writes and destructive calls.

## How it works

```
client ──OAuth──▶ LiteLLM /mcp/litellm_admin ──Bearer <service key>──▶ litellm-admin-mcp ──▶ LiteLLM management API
```

- LiteLLM calls the sidecar with the bearer token configured on the MCP server entry. The sidecar forwards that
  token to the management API, so it acts with the rights of that key. It stores no credential itself
  (`LITELLM_API_KEY` is an optional fallback).
- Requests without a bearer token (and without the fallback) are refused.
- DNS rebinding protection is on: only the hosts in `ADMIN_MCP_ALLOWED_HOSTS` are accepted.

## Setup

1. **Run the sidecar** on the same Docker network as LiteLLM, without publishing its port.
   See [`docker-compose.example.yml`](docker-compose.example.yml). Set `PROXY_BASE_URL` on LiteLLM to its public
   URL, otherwise OAuth discovery advertises the wrong address.
2. **Create a service user and key** in LiteLLM: a user with role `proxy_admin`, and a virtual key for it.
3. **Register the sidecar** in LiteLLM (UI: MCP Servers → Add, or `POST /v1/mcp/server`):

   ```json
   {
     "server_name": "litellm_admin",
     "url": "http://litellm-admin-mcp:8080/mcp",
     "transport": "http",
     "auth_type": "bearer_token",
     "credentials": {"auth_value": "<the service key>"},
     "description": "LiteLLM administration"
   }
   ```

   Server names must not contain `-` (LiteLLM uses it as the tool prefix separator). Tools then appear as
   `litellm_admin-<tool>`.
4. **Connect a client** to `https://<your-litellm>/mcp/litellm_admin`. LiteLLM advertises itself as the OAuth
   authorization server and supports dynamic client registration; sign in with a LiteLLM UI login.

## Access control

LiteLLM's MCP access is closed by default. Proxy admins see every MCP server; other users see only the servers
granted to them, to their team, or through an access group (`object_permission.mcp_servers` on `/user/new`
or `/user/update`). This also applies to tokens obtained through the OAuth sign-in, so you can give a user
their own login and only the MCP servers they should see. Do not grant `litellm_admin` to anyone who should not
administer the gateway.

## Secret references (optional)

Tool arguments may contain `${SECRET_NAME}`. The value comes from the sidecar's environment (only variables
starting with `SECRET_`), and every secret value is replaced by its reference in tool results. This lets an
agent write a token (for example an upstream MCP server's `auth_value`) without the token passing through the
model. Unknown references are rejected. Tokens you enter yourself in LiteLLM's UI need none of this.

## Settings

| Variable | Default | |
| --- | --- | --- |
| `LITELLM_BASE_URL` | `http://litellm:4000` | Management API base URL |
| `LITELLM_API_KEY` | unset | Fallback key when the request has no bearer token |
| `ADMIN_MCP_READ_ONLY` | `false` | Only reads (and read-only POSTs); write tools are not registered |
| `ADMIN_MCP_MAX_RESULT_CHARS` | `40000` | Truncate long results (tools also take `max_chars`) |
| `ADMIN_MCP_TIMEOUT_SECONDS` | `60` | Upstream request timeout |
| `ADMIN_MCP_ALLOWED_HOSTS` | `litellm-admin-mcp:*,localhost:*,127.0.0.1:*` | Accepted `Host` headers (`*` disables the check) |
| `ADMIN_MCP_HOST`, `ADMIN_MCP_PORT` | `0.0.0.0`, `8080` | Listen address |
| `ADMIN_MCP_LOG_LEVEL` | `INFO` | Log level (requests are logged as method, path, status) |

Endpoints: `/mcp` (streamable HTTP, stateless) and `/healthz`.

## Test

`test/` has a local stack (LiteLLM, Postgres, the sidecar; test credentials only) and an end-to-end test that
registers the sidecar, drives every tool through the gateway, and checks access control and OAuth discovery.

```sh
cd test
docker compose up -d --build
docker compose run --rm -v "$PWD/e2e.py:/app/e2e.py:ro" litellm-admin-mcp python /app/e2e.py
docker compose down -v
```

## License

MIT
