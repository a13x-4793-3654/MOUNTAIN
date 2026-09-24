import { authenticatedFetch } from "./client";

// Mirrors app/backend/app/directory/schemas.py. LDAP numeric values are strings.
export type AttributeSyntax =
  | "text" | "boolean" | "integer" | "large_integer" | "time" | "dn" | "oid"
  | "binary" | "security_descriptor" | "dn_binary" | "dn_string" | "sid";

export interface DirectoryStatus {
  enabled: boolean;
  available: boolean;
  message: string;
  active_domain_controller?: string | null;
  failover_enabled?: boolean;
  degraded?: boolean;
  protocol_version?: number;
}
export interface DirectoryAccess { enabled: boolean; can_self_service: boolean; is_operator: boolean; can_approve: boolean }
export interface UserSummary {
  id: string;
  dn: string;
  account_name: string;
  display_name: string;
  user_principal_name: string | null;
}
export interface UserPage { items: UserSummary[]; next_cursor: string | null }
export interface DirectoryAttribute {
  name: string;
  syntax: AttributeSyntax;
  single_valued: boolean;
  writable: boolean;
  required: boolean;
  range_lower: number | null;
  range_upper: number | null;
  values: string[];
  value_state: "present" | "absent" | "write_only";
  special_action: "password" | "rename" | "move" | null;
  readonly_reason: string | null;
  security_descriptor_flags: number | null;
}
export interface UserDetail extends UserSummary {
  version: string;
  attributes: DirectoryAttribute[];
  domain_controller?: string | null;
}
export interface AttributeChange { name: string; values: string[]; security_descriptor_flags?: number | null }
export interface Mutation { operation_id: string; expected_version: string; confirmed: true }
export interface UpdateAttributes extends Mutation { changes: AttributeChange[] }
export type ResetPassword = Mutation;
export interface ChangeOwnPassword extends Mutation {
  current_password: string;
  new_password: string;
  new_password_confirmation: string;
}
export interface OwnDirectoryUser extends UserSummary { version: string; domain_controller: string | null }
export interface RenameUser extends Mutation { new_name?: string | null; new_parent_dn?: string | null }
export interface Operation {
  operation_id: string;
  user_id: string;
  actor_id: string;
  action: "attributes" | "password" | "password_change" | "rename";
  status: "pending" | "succeeded" | "failed" | "unknown";
  attribute_names: string[];
  started_at: string;
  completed_at: string | null;
  code: string | null;
  message: string;
  domain_controller?: string | null;
  approval_request_id?: string | null;
  requester_id?: string | null;
  approver_id?: string | null;
}
export interface AssistedPasswordResult {
  operation: Operation;
  password_reveal_available: boolean;
  reveal_expires_at: string | null;
}
export interface PasswordReveal { operation_id: string; temporary_password: string }
export type ApprovalStatus = "pending" | "processing" | "succeeded" | "failed" | "unknown" | "rejected" | "cancelled" | "stale" | "expired";
export interface ApprovalRequest {
  id: string;
  user: UserSummary;
  requested_by: string;
  requested_by_name: string;
  approved_by: string | null;
  approved_by_name: string | null;
  requested_at: string;
  expires_at: string;
  approved_at: string | null;
  completed_at: string | null;
  status: ApprovalStatus;
  changes: AttributeChange[];
  reason: string | null;
  message: string;
  domain_controller: string | null;
  operation: Operation | null;
}
export interface ApprovalPage { items: ApprovalRequest[]; next_cursor: string | null }
export interface AttributePreview { user: UserDetail; changes: AttributeChange[]; baseline_hash: string; requires_approval: boolean }
export interface ApprovalReview {
  request: ApprovalRequest;
  preview: AttributePreview;
  can_approve: boolean;
  review_token: string | null;
  review_expires_at: string | null;
}
export interface CreateApproval extends UpdateAttributes { reason?: string }
export interface OperationPage { items: Operation[]; next_cursor: string | null }
export type DirectoryEdit =
  | { action: "attributes"; changes: AttributeChange[]; reason?: string }
  | { action: "password" }
  | { action: "rename"; new_name?: string; new_parent_dn?: string };

export const DIRECTORY_MAX_BYTES = 2 * 1024 * 1024;
export const DIRECTORY_MAX_FIELD = 1024 * 1024;
export class DirectoryApiError extends Error {
  constructor(message: string, public readonly status: number) { super(message); }
}
export function directoryError(error: unknown): string {
  return error instanceof DirectoryApiError ? error.message
    : "通信結果を確認できません。接続を確認してください。変更要求は再送信せず、操作状況を確認してください。";
}
function detailMessage(value: unknown): string | undefined {
  if (!value || typeof value !== "object" || !("detail" in value)) return;
  if (typeof value.detail === "string") return value.detail;
  if (Array.isArray(value.detail)) {
    const messages = value.detail.flatMap((entry: unknown) => {
      if (typeof entry === "string") return [entry];
      if (entry && typeof entry === "object" && "msg" in entry && typeof entry.msg === "string") return [entry.msg];
      return [];
    });
    if (messages.length) return messages.join(" / ");
  }
}
async function request<T>(path: string, body?: object, signal?: AbortSignal): Promise<T> {
  const serialized = body === undefined ? undefined : JSON.stringify(body);
  if (serialized && new TextEncoder().encode(serialized).length > DIRECTORY_MAX_BYTES) {
    throw new DirectoryApiError("要求が 2 MiB を超えています。変更内容を減らしてください。", 413);
  }
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener("abort", abort, { once: true });
  if (signal?.aborted) controller.abort();
  const timer = setTimeout(abort, 150000);
  try {
    const response = await authenticatedFetch(`/api/directory${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers: { Accept: "application/json", ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
      body: serialized, signal: controller.signal, cache: "no-store",
    });
    if (!response.ok) {
      let message = response.status === 503
        ? "Active Directory は利用できません。開発用認証では使用できません。認証・Windows コネクターの設定を管理者に確認してください。"
        : `Active Directory API エラー (${response.status})。`;
      const text = await response.text();
      if (text) {
        try {
          const error: unknown = JSON.parse(text);
          message = detailMessage(error) ?? message;
        } catch (error) {
          if (!(error instanceof SyntaxError)) throw error;
        }
      }
      throw new DirectoryApiError(message, response.status);
    }
    return await response.json();
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}
function pageQuery(cursor?: string | null): URLSearchParams {
  const query = new URLSearchParams({ limit: "50" });
  if (cursor) query.set("cursor", cursor);
  return query;
}
export const getDirectoryStatus = (signal?: AbortSignal) => request<DirectoryStatus>("/status", undefined, signal);
export const getDirectoryAccess = (signal?: AbortSignal) => request<DirectoryAccess>("/access", undefined, signal);
export const getOwnDirectoryUser = (signal?: AbortSignal) => request<OwnDirectoryUser>("/self", undefined, signal);
export const changeOwnDirectoryPassword = (body: ChangeOwnPassword) => request<Operation>("/self/password", body);
export const getOwnDirectoryOperation = (id: string) => request<Operation>(`/self/operations/${encodeURIComponent(id)}`);
export const resetDirectoryPassword = (id: string, body: ResetPassword) =>
  request<AssistedPasswordResult>(`/users/${encodeURIComponent(id)}/password`, body);
export const revealDirectoryPassword = (id: string) =>
  request<PasswordReveal>(`/operations/${encodeURIComponent(id)}/password/reveal`, { confirmed: true });
export const createDirectoryApproval = (id: string, body: CreateApproval) =>
  request<ApprovalRequest>(`/users/${encodeURIComponent(id)}/approvals`, body);
export function getDirectoryApprovals(status?: ApprovalStatus, userId?: string, cursor?: string | null, signal?: AbortSignal) {
  const query = pageQuery(cursor);
  if (status) query.set("status", status);
  if (userId) query.set("user_id", userId);
  return request<ApprovalPage>(`/approvals?${query}`, undefined, signal);
}
export const getDirectoryApproval = (id: string, signal?: AbortSignal) =>
  request<ApprovalRequest>(`/approvals/${encodeURIComponent(id)}`, undefined, signal);
export const reviewDirectoryApproval = (id: string) =>
  request<ApprovalReview>(`/approvals/${encodeURIComponent(id)}/review`, {});
export const approveDirectoryApproval = (id: string, reviewToken: string) =>
  request<ApprovalRequest>(`/approvals/${encodeURIComponent(id)}/approve`, { review_token: reviewToken, confirmed: true });
export const rejectDirectoryApproval = (id: string, reason: string) =>
  request<ApprovalRequest>(`/approvals/${encodeURIComponent(id)}/reject`, { reason });
export const cancelDirectoryApproval = (id: string) =>
  request<ApprovalRequest>(`/approvals/${encodeURIComponent(id)}/cancel`, {});
export function getDirectoryUsers(q: string, cursor?: string | null, signal?: AbortSignal): Promise<UserPage> {
  if (q.length > 100) return Promise.reject(new DirectoryApiError("検索語は 100 文字以内で入力してください。", 422));
  const query = pageQuery(cursor);
  query.set("q", q);
  return request(`/users?${query}`, undefined, signal);
}
export const getDirectoryUser = (id: string, signal?: AbortSignal) =>
  request<UserDetail>(`/users/${encodeURIComponent(id)}`, undefined, signal);
export function getDirectoryOperations(userId?: string, cursor?: string | null, signal?: AbortSignal): Promise<OperationPage> {
  const query = pageQuery(cursor);
  if (userId) query.set("user_id", userId);
  return request(`/operations?${query}`, undefined, signal);
}
export const getDirectoryOperation = (id: string) =>
  request<Operation>(`/operations/${encodeURIComponent(id)}`);
export function sendDirectoryEdit(userId: string, mutation: Mutation, edit: Exclude<DirectoryEdit, { action: "password" }>): Promise<Operation> {
  const path = `/users/${encodeURIComponent(userId)}/${edit.action}`;
  switch (edit.action) {
    case "attributes": {
      const body: UpdateAttributes = { ...mutation, changes: edit.changes };
      return request(path, body);
    }
    case "rename": {
      const body: RenameUser = { ...mutation, new_name: edit.new_name, new_parent_dn: edit.new_parent_dn };
      return request(path, body);
    }
  }
}
