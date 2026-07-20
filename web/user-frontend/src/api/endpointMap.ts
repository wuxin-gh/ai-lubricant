/**
 * Endpoint mapping layer (path 2): map the generated ``Api.ts`` method names to
 * our FastAPI routes without regenerating the 8122-line client.
 *
 * Background: ``src/api/Api.ts`` is generated from MonkeyCode's Go backend
 * swagger. Our backend is FastAPI with routes under ``/api/v1/users/*``. Rather
 * than force our routes to match the swagger operationIds, we map the method
 * names to real routes here and adapt the response envelope to the shape the
 * frontend expects (``{code, message, data}`` with ``code === 0`` on success).
 *
 * Method-name convention (swagger-generated): a path is encoded as PascalCase
 * segments + a verb suffix (List/Detail/Create/Update/Delete). Path params are
 * passed positionally via ``extrax`` at call sites. ``params`` is the query for
 * GET/DELETE and the JSON body for POST/PUT.
 *
 * Only the domains we have actually implemented are mapped. Unmapped methods
 * resolve to a clean "not implemented" envelope so the UI degrades gracefully
 * instead of crashing — this lets the portal boot and the implemented pages
 * work while the VM/agent-compose-dependent surfaces stay dormant.
 */

export type HttpVerb = "GET" | "POST" | "PUT" | "DELETE";

export interface EndpointSpec {
  method: HttpVerb;
  /**
   * Path template. ``{0}``/``{1}`` are filled positionally from ``extrax``.
   * All paths are relative to the app origin (same-origin; dev server proxies
   * ``/api`` to the backend, matching the vendored vite config).
   */
  path: string;
  /**
   * Optional response reshaper: our REST responses (e.g. ``{total, rows}``) are
   * adapted to the key the frontend reads (e.g. ``{tasks: [...]}``). Receives the
   * raw parsed JSON body and returns the ``data`` payload.
   */
  transform?: (raw: any) => any;
}

/** Wrap a list under a named key, tolerating both ``{rows}`` and bare arrays. */
function listUnder(key: string): (raw: any) => any {
  return (raw: any) => {
    const rows = Array.isArray(raw) ? raw : raw?.rows ?? raw?.data ?? [];
    return { [key]: rows, total: raw?.total, page: raw?.page, page_size: raw?.page_size };
  };
}

/**
 * The endpoint table. Keys are ``Api.ts`` method names. Extend this as more
 * backend domains land. A missing entry is NOT an error — see ``resolveEndpoint``.
 */
export const ENDPOINT_MAP: Record<string, EndpointSpec> = {
  // ---- Auth / user (Phase A) ---------------------------------------------
  v1UsersPasswordLoginCreate: { method: "POST", path: "/api/v1/users/password-login" },
  v1UsersStatusList: { method: "GET", path: "/api/v1/users/status" },
  v1UsersLogoutCreate: { method: "POST", path: "/api/v1/users/logout" },
  v1UsersMembersList: { method: "GET", path: "/api/v1/users/members" },

  // ---- Runtime keys (Phase B) --------------------------------------------
  v1UsersModelGatewayRuntimeKeysList: {
    method: "GET",
    path: "/api/v1/users/model-gateway/runtime-keys",
  },
  v1UsersModelGatewayRuntimeKeysCreate: {
    method: "POST",
    path: "/api/v1/users/model-gateway/runtime-keys",
  },
  v1UsersModelGatewayRuntimeKeysDelete: {
    method: "DELETE",
    path: "/api/v1/users/model-gateway/runtime-keys/{0}",
  },

  // ---- Tasks (Phase C) ----------------------------------------------------
  v1UsersTasksList: { method: "GET", path: "/api/v1/users/tasks", transform: listUnder("tasks") },
  v1UsersTasksDetail: { method: "GET", path: "/api/v1/users/tasks/{0}" },
  v1UsersTasksCreate: { method: "POST", path: "/api/v1/users/tasks" },
  v1UsersTasksUpdate: { method: "PUT", path: "/api/v1/users/tasks/{0}" },
  v1UsersTasksDelete: { method: "DELETE", path: "/api/v1/users/tasks/{0}" },
  v1UsersTasksStopUpdate: { method: "PUT", path: "/api/v1/users/tasks/stop" },

  // ---- Projects (Phase C) -------------------------------------------------
  v1UsersProjectsList: {
    method: "GET",
    path: "/api/v1/users/projects",
    transform: listUnder("projects"),
  },
  v1UsersProjectsDetail: { method: "GET", path: "/api/v1/users/projects/{0}" },
  v1UsersProjectsCreate: { method: "POST", path: "/api/v1/users/projects" },
  v1UsersProjectsUpdate: { method: "PUT", path: "/api/v1/users/projects/{0}" },
  v1UsersProjectsDelete: { method: "DELETE", path: "/api/v1/users/projects/{0}" },
  v1UsersProjectsCollaboratorsList: {
    method: "GET",
    path: "/api/v1/users/projects/{0}/collaborators",
  },
  v1UsersProjectsCollaboratorsCreate: {
    method: "POST",
    path: "/api/v1/users/projects/{0}/collaborators",
  },
  v1UsersProjectsCollaboratorsDelete: {
    method: "DELETE",
    path: "/api/v1/users/projects/{0}/collaborators/{1}",
  },
  v1UsersProjectsIssuesList: { method: "GET", path: "/api/v1/users/projects/{0}/issues" },
  v1UsersProjectsIssuesCreate: { method: "POST", path: "/api/v1/users/projects/{0}/issues" },
  v1UsersProjectsIssuesUpdate: {
    method: "PUT",
    path: "/api/v1/users/projects/{0}/issues/{1}",
  },
  v1UsersProjectsIssuesCommentsList: {
    method: "GET",
    path: "/api/v1/users/projects/{0}/issues/{1}/comments",
  },
  v1UsersProjectsIssuesCommentsCreate: {
    method: "POST",
    path: "/api/v1/users/projects/{0}/issues/{1}/comments",
  },

  // ---- Git identities / bots (Phase C) -----------------------------------
  v1UsersGitIdentitiesList: { method: "GET", path: "/api/v1/users/git-identities" },
  v1UsersGitIdentitiesDetail: { method: "GET", path: "/api/v1/users/git-identities/{0}" },
  v1UsersGitIdentitiesCreate: { method: "POST", path: "/api/v1/users/git-identities" },
  v1UsersGitIdentitiesUpdate: { method: "PUT", path: "/api/v1/users/git-identities/{0}" },
  v1UsersGitIdentitiesDelete: { method: "DELETE", path: "/api/v1/users/git-identities/{0}" },
  v1UsersGitBotsList: { method: "GET", path: "/api/v1/users/git-bots" },
  v1UsersGitBotsCreate: { method: "POST", path: "/api/v1/users/git-bots" },
  v1UsersGitBotsUpdate: { method: "PUT", path: "/api/v1/users/git-bots/{0}" },
  v1UsersGitBotsDelete: { method: "DELETE", path: "/api/v1/users/git-bots/{0}" },

  // ---- Hosts / VMs / images (Phase C, read-only) -------------------------
  v1UsersHostsList: { method: "GET", path: "/api/v1/users/hosts", transform: listUnder("hosts") },
  v1UsersModelsList: {
    method: "GET",
    path: "/api/v1/users/models",
    transform: listUnder("models"),
  },
  v1UsersImagesList: {
    method: "GET",
    path: "/api/v1/users/images",
    transform: listUnder("images"),
  },

  // ---- MCP hub (Phase D) --------------------------------------------------
  v1UsersMcpUpstreamsList: { method: "GET", path: "/api/v1/users/mcp/upstreams" },
  v1UsersMcpUpstreamsCreate: { method: "POST", path: "/api/v1/users/mcp/upstreams" },
  v1UsersMcpUpstreamsUpdate: { method: "PUT", path: "/api/v1/users/mcp/upstreams/{0}" },
  v1UsersMcpUpstreamsDelete: { method: "DELETE", path: "/api/v1/users/mcp/upstreams/{0}" },
  v1UsersMcpUpstreamsSyncCreate: { method: "POST", path: "/api/v1/users/mcp/upstreams/{0}/sync" },
  v1UsersMcpToolsUpdate: { method: "PUT", path: "/api/v1/users/mcp/tools/{0}" },

  // ---- Skills / plugins (Phase D) ----------------------------------------
  v1SkillsList: { method: "GET", path: "/api/v1/skills" },
  v1PluginsList: { method: "GET", path: "/api/v1/plugins" },

  // ---- Notify (Phase D) ---------------------------------------------------
  v1UsersNotifyChannelsList: { method: "GET", path: "/api/v1/users/notify/channels" },
  v1UsersNotifyChannelsCreate: { method: "POST", path: "/api/v1/users/notify/channels" },
  v1UsersNotifyChannelsUpdate: { method: "PUT", path: "/api/v1/users/notify/channels/{0}" },
  v1UsersNotifyChannelsDelete: { method: "DELETE", path: "/api/v1/users/notify/channels/{0}" },
  v1UsersNotifyEventTypesList: { method: "GET", path: "/api/v1/users/notify/event-types" },
};

export interface ResolvedEndpoint {
  spec: EndpointSpec;
  url: string;
}

/** Fill ``{0}``/``{1}`` placeholders from the positional ``extrax`` array. */
function fillPath(template: string, extrax: string[]): string {
  return template.replace(/\{(\d+)\}/g, (_m, idx) => {
    const value = extrax[Number(idx)];
    return value != null ? encodeURIComponent(String(value)) : "";
  });
}

/**
 * Resolve a method name to a concrete request, or ``null`` when unmapped.
 * Callers treat ``null`` as "not implemented" and return a clean envelope.
 */
export function resolveEndpoint(methodName: string, extrax: string[]): ResolvedEndpoint | null {
  const spec = ENDPOINT_MAP[methodName];
  if (!spec) return null;
  return { spec, url: fillPath(spec.path, extrax) };
}
