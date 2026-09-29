// JIT（特権ロールの一時付与）API。承認・申請・定義変更はパスキー再認証済みトークンで送る。
import { acquireApiToken } from "../auth/token";

export interface JitRole { id: string; name: string; privileged: boolean | null }

export interface JitDefinitionOption {
  id: string; version: number; name: string; description: string; attested: boolean; roles: JitRole[];
  default_minutes: number; max_minutes: number; allow_self_approval: boolean; can_self_approve: boolean;
  revoke_sessions: boolean;
}

export type JitStatus =
  | "pending" | "approved" | "activating" | "active" | "ended" | "rejected" | "cancelled" | "expired" | "failed";

export interface JitAssignment {
  role_id: string; status: string; assignment_id: string | null; created_at: string | null;
  removed_at: string | null; checked_at: string | null; error_code: string | null;
}

export interface JitRequest {
  id: string; definition_id: string; definition_name: string | null; definition_version: number;
  roles: JitRole[]; requester_oid: string; requester_upn: string | null; requester_name: string | null;
  justification: string; minutes: number; status: JitStatus; created_at: string | null;
  approval_deadline: string | null; approval_overdue: boolean; decided_at: string | null;
  approver_name: string | null; approver_upn: string | null; decision_comment: string | null;
  self_approved: boolean; activated_at: string | null; expires_at: string | null;
  end_requested_at: string | null; end_requested_by_name: string | null; end_reason: string | null;
  ended_at: string | null; failure_code: string | null; assignments?: JitAssignment[];
}

export interface JitWorkerStatus {
  healthy: boolean; heartbeat_at: string | null; last_success_at: string | null;
  last_reconcile_at: string | null; last_catalog_at: string | null; policy_ok: boolean | null;
  policy_checked_at: string | null; policy_error: string | null; last_error_code: string | null;
}

export interface JitOverview {
  me: { oid: string; name: string; upn: string | null; is_admin: boolean; is_approver: boolean; protected: boolean };
  limits: { max_minutes: number; min_minutes: number; approval_timeout_minutes: number; step_up_max_age_seconds: number };
  definitions: JitDefinitionOption[];
  my_requests: JitRequest[];
  approvals: JitRequest[];
  worker: JitWorkerStatus;
}

export interface JitDefinitionContent {
  name: string; description: string; role_ids: string[]; eligible_group_id: string; approver_group_id: string;
  exclude_group_ids: string[]; allow_self_approval: boolean; revoke_sessions: boolean; enabled: boolean;
  default_minutes: number; max_minutes: number;
}

export interface JitAdminDefinition {
  id: string; version: number; enabled: boolean; attested: boolean; attest_error: string | null;
  updated_at: string | null; updated_by_name: string | null; content: JitDefinitionContent;
}

export interface JitAdminDefinitions {
  definitions: JitAdminDefinition[];
  group_names: Record<string, string | null>;
  roles: JitRole[];
}

export interface JitAlert {
  id: string; at: string; kind: string; severity: "info" | "warning" | "critical"; message: string;
  request_id: string | null; acknowledged_at: string | null; acknowledged_by_name: string | null;
}

export interface JitStanding {
  assignment_id: string; role_id: string; role_name: string; principal_id: string; principal_type: string | null;
  principal_name: string | null; principal_upn: string | null; protected: boolean; status: "baseline" | "new";
  first_seen: string; last_seen: string;
}

export interface JitMonitor {
  worker: JitWorkerStatus; alerts: JitAlert[]; standing: JitStanding[]; active: JitRequest[];
  outbox: Record<string, number>;
}

export interface JitAuditEntry {
  seq: number; at: string; actor_type: string; actor_name: string | null; action: string;
  request_id: string | null; definition_id: string | null; detail: Record<string, unknown>;
}

export interface JitAudit {
  total: number; offset: number; chain: { ok: boolean; entries: number; first_invalid_seq: number | null };
  items: JitAuditEntry[];
}

export class JitApiError extends Error {
  constructor(message: string, public status: number, public code: string | null) {
    super(message);
  }
}

async function call<T>(method: string, url: string, body?: unknown, stepUpToken?: string): Promise<T> {
  const token = stepUpToken ?? (await acquireApiToken());
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(url, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined });
  if (!res.ok) {
    let message = `処理できませんでした（${res.status}）。`;
    let code: string | null = null;
    try {
      const j = await res.json();
      if (j?.detail && typeof j.detail === "object") {
        message = j.detail.message ?? message;
        code = j.detail.code ?? null;
      } else if (typeof j?.detail === "string") {
        message = j.detail;
      }
    } catch {
      /* ignore */
    }
    throw new JitApiError(message, res.status, code);
  }
  return (await res.json()) as T;
}

export const fetchJitOverview = () => call<JitOverview>("GET", "/api/jit/overview");

export const createJitRequest = (
  body: { definition_id: string; minutes: number; justification: string; self_approve: boolean }, token: string,
) => call<{ id: string; status: JitStatus }>("POST", "/api/jit/requests", body, token);

export const approveJitRequest = (id: string, comment: string, token: string) =>
  call<{ id: string; status: JitStatus }>("POST", `/api/jit/requests/${encodeURIComponent(id)}/approve`, { comment }, token);

export const rejectJitRequest = (id: string, comment: string) =>
  call<{ id: string; status: JitStatus }>("POST", `/api/jit/requests/${encodeURIComponent(id)}/reject`, { comment });

export const cancelJitRequest = (id: string) =>
  call<{ id: string; status: JitStatus }>("POST", `/api/jit/requests/${encodeURIComponent(id)}/cancel`, {});

export const endJitRequest = (id: string, comment = "") =>
  call<{ id: string; end_reason: string }>("POST", `/api/jit/requests/${encodeURIComponent(id)}/end`, { comment });

export const fetchJitDefinitions = () => call<JitAdminDefinitions>("GET", "/api/jit/admin/definitions");

export const saveJitDefinition = (body: JitDefinitionContent & { version?: number }, token: string, id?: string) =>
  id
    ? call<{ id: string; version: number }>("PUT", `/api/jit/admin/definitions/${encodeURIComponent(id)}`, body, token)
    : call<{ id: string; version: number }>("POST", "/api/jit/admin/definitions", body, token);

export const fetchJitMonitor = () => call<JitMonitor>("GET", "/api/jit/admin/monitor");

export const fetchJitAudit = (offset: number) =>
  call<JitAudit>("GET", `/api/jit/admin/audit?offset=${offset}&limit=50`);

export const fetchJitRequests = (status: string, offset: number) =>
  call<{ total: number; offset: number; items: JitRequest[] }>(
    "GET", `/api/jit/admin/requests?${new URLSearchParams({ ...(status ? { status } : {}), offset: String(offset), limit: "50" })}`,
  );

export const acknowledgeJitAlert = (id: string) =>
  call<{ id: string }>("POST", `/api/jit/admin/alerts/${encodeURIComponent(id)}/ack`, {});
