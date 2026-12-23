import type { ChatsRequest } from "@switch-console/switch-client/client/chats-client";
import { LONG_REQUEST_TIMEOUT_MS, REQUEST_TIMEOUT_MS, gatewayFetch } from "./gatewayFetch";

/** Where the dashboard reaches its server's gateway. */
export const GATEWAY_BASE = "/gateway";

/** A failed gateway call that keeps what the server said: the status, for
 * callers that branch on it, and `detail` as sent. `message` is `detail`
 * rendered as text. */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;
  readonly code: string | null;
  /** The route's whole answer, for a caller that reads more of it than `detail` (a vendor's checks, say). */
  body: unknown = null;

  constructor(status: number, detail: unknown, message: string, code: string | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.code = code;
  }
}

/** FastAPI's `detail` is a string for HTTPException, an array of validation
 * objects for a 422, and an object for the structured errors (tenant
 * resolution's `{error, message, ...}`). Render all three as text so no error
 * surfaces as "[object Object]". */
export function errorText(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((d) => (d && typeof d === "object" && "msg" in d ? String(d.msg) : null))
      .filter((m): m is string => m !== null);
    if (msgs.length > 0) return msgs.join("; ");
  }
  if (detail && typeof detail === "object") {
    const record = detail as Record<string, unknown>;
    if (typeof record.message === "string") return record.message;
    if (typeof record.error === "string") return record.error;
  }
  return fallback;
}

/** The error a failed answer carries: its status, and the server's reason
 * as text. */
export async function failure(res: Response): Promise<ApiError> {
  const payload = await res.json().catch(() => null);
  const detail = payload?.detail ?? null;
  const code = typeof payload?.code === "string" ? payload.code : null;
  const error = new ApiError(res.status, detail, errorText(detail, `${res.status} ${res.statusText}`), code);
  error.body = payload;
  return error;
}

/**
 * The `call` the switch-client library's clients take: a gateway route
 * through `gatewayFetch` (its timeout, workspace guard and session signals),
 * throwing an `ApiError` with the server's reason for any refusal.
 */
export async function gatewayCall(path: string, request: ChatsRequest): Promise<Response> {
  const json = request.body !== undefined;
  const res = await gatewayFetch(
    `${GATEWAY_BASE}${path}`,
    {
      method: request.method ?? "GET",
      headers: { ...(json ? { "Content-Type": "application/json" } : {}), ...request.headers },
      body: request.formData ?? (json ? JSON.stringify(request.body) : undefined),
      signal: request.signal,
    },
    request.slow ? LONG_REQUEST_TIMEOUT_MS : REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return res;
}

/** A refusal from a management route, with the contract's reason code. */
export class ManagementApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "ManagementApiError";
  }
}

/** Reads the error envelope, falling back to the status line for anything else. */
export async function managementError(res: Response): Promise<ManagementApiError> {
  const body: unknown = await res.json().catch(() => null);
  const error =
    body && typeof body === "object" && "error" in body
      ? (body as { error: unknown }).error
      : null;
  if (error && typeof error === "object") {
    const { code, message } = error as { code?: unknown; message?: unknown };
    if (typeof code === "string" && typeof message === "string")
      return new ManagementApiError(res.status, code, message);
  }
  return new ManagementApiError(res.status, "http_error", `${res.status} ${res.statusText}`);
}

/**
 * Reads a refusal from the routes beside management (Organization › Devices,
 * Switch Cloud machines): the gateway's `detail` sentence, with the route's
 * `code` where it names one, as the Switch Cloud update route does; else the
 * management envelope.
 */
async function besideManagementError(res: Response): Promise<ManagementApiError> {
  const body: unknown = await res
    .clone()
    .json()
    .catch(() => null);
  const record = body && typeof body === "object" ? (body as Record<string, unknown>) : null;
  if (typeof record?.detail === "string")
    return new ManagementApiError(
      res.status,
      typeof record.code === "string" ? record.code : "http_error",
      record.detail,
    );
  return managementError(res);
}

/**
 * The `call` the library's `ManagementClient` takes: a gateway route through
 * `gatewayFetch`, throwing a `ManagementApiError` with the route's reason
 * code for any refusal.
 */
export async function managementCall(path: string, request: ChatsRequest): Promise<Response> {
  const json = request.body !== undefined;
  const res = await gatewayFetch(`${GATEWAY_BASE}${path}`, {
    method: request.method ?? "GET",
    headers: json ? { "Content-Type": "application/json" } : undefined,
    body: json ? JSON.stringify(request.body) : undefined,
  });
  if (!res.ok)
    throw await (path.startsWith("/management/") ? managementError(res) : besideManagementError(res));
  return res;
}
