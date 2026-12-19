import { authenticatedFetch } from "./client";
import type { UserDetail } from "./directory";

export type RecoveryKind = "password" | "tap";
export interface CloudRecoveryConfig {
  enabled: boolean;
  password_enabled: boolean;
  tap_minutes: number;
}
export interface CloudRecoveryResult {
  operation_id: string;
  user_id: string;
  kind: RecoveryKind;
  state: "processing" | "pending" | "succeeded" | "failed" | "unknown" | "expired";
  message: string;
  expires_at: string;
  reveal_available: boolean;
  consumed: boolean;
}
interface CloudRecoveryReveal { operation_id: string; kind: RecoveryKind; value: string }
const base = "/api/directory";
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
function config(value: unknown): value is CloudRecoveryConfig {
  return record(value) && typeof value.enabled === "boolean" && typeof value.password_enabled === "boolean" &&
    typeof value.tap_minutes === "number" && value.tap_minutes >= 10 && value.tap_minutes <= 60;
}
function result(value: unknown): value is CloudRecoveryResult {
  return record(value) && typeof value.operation_id === "string" && uuid.test(value.operation_id) &&
    typeof value.user_id === "string" && uuid.test(value.user_id) &&
    (value.kind === "password" || value.kind === "tap") &&
    ["processing", "pending", "succeeded", "failed", "unknown", "expired"].some((state) => state === value.state) &&
    typeof value.message === "string" && typeof value.expires_at === "string" &&
    Number.isFinite(Date.parse(value.expires_at)) && typeof value.reveal_available === "boolean" &&
    typeof value.consumed === "boolean";
}
function reveal(value: unknown): value is CloudRecoveryReveal {
  return record(value) && typeof value.operation_id === "string" && uuid.test(value.operation_id) &&
    (value.kind === "password" || value.kind === "tap") && typeof value.value === "string" && !!value.value;
}
async function request<T>(path: string, valid: (value: unknown) => value is T, body?: unknown): Promise<T> {
  const response = await authenticatedFetch(base + path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const value: unknown = await response.json();
  if (!response.ok) {
    throw new Error(record(value) && typeof value.detail === "string" ? value.detail : "復旧処理を確認できませんでした。");
  }
  if (!valid(value)) throw new Error("復旧処理の応答を確認できません。再発行はせず元の操作 ID で確認してください。");
  return value;
}
export const getCloudRecoveryConfig = () => request("/cloud-recovery/config", config);
export const getCloudRecovery = (id: string) => request(`/cloud-recovery/${encodeURIComponent(id)}`, result);
export const revealCloudRecovery = (id: string) => request(`/cloud-recovery/${encodeURIComponent(id)}/reveal`, reveal, {
  confirmed: true,
});
export const startCloudRecovery = (user: UserDetail, kind: RecoveryKind, id: string) => request(
  `/users/${encodeURIComponent(user.id)}/cloud-recovery`, result,
  { operation_id: id, expected_version: user.version, confirmed: true, kind },
);
