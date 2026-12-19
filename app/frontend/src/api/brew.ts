import { acquireApiToken } from "../auth/token";

export type BrewStage =
  | "start" | "contact" | "verify" | "pending" | "issuing"
  | "approved" | "rejected" | "expired" | "locked" | "failed";

export interface BrewContact {
  id: string;
  kind: "email" | "phone";
  label: string;
}

export interface BrewLinked {
  status: "available" | "presenting" | "retrieved" | "failed" | "expired" | "exhausted";
  attempts_left: number;
  provider?: string;
  qr_code?: string;
  url?: string;
  expires_at?: string;
}

export interface BrewSession {
  stage: BrewStage;
  request_id?: string;
  contacts?: BrewContact[];
  contact_label?: string;
  otp_expires_at?: string;
  expires_at?: string;
  tap?: string;
  tap_expires_at?: string;
  reason?: string;
  notification_warning?: string;
  linked?: BrewLinked;
}

export interface BrewApproval {
  request_id: string;
  upn: string;
  display_name: string;
  contact_label: string;
  requested_at: string;
  decided_at?: string;
  expires_at: string;
  stage: Exclude<BrewStage, "start" | "contact" | "verify" | "locked">;
  reason?: string;
  approver_name?: string;
  notification_warning?: string;
}

export interface BrewEnrollment {
  stage: "preparation";
  // Display name of the identity verification partner configured on the server.
  provider: string;
  account: { oid: string; upn: string; name: string };
  credential_status: "unknown";
  capabilities: { kyc_start: false; face_check: false; automatic_tap: false };
  requirements: {
    code: "credential_specification" | "integration_contract" | "pricing";
    status: "unconfirmed";
  }[];
}

export class BrewApiError extends Error {
  constructor(message: string, public readonly status: number) {
    super(message);
  }
}

export async function brewRequest<T>(
  path: string,
  body?: unknown,
  signedIn = false,
  signal?: AbortSignal,
  bearer?: string,
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    headers["X-Brew-Request"] = "1";
  }
  // Public recovery must never attempt to acquire an Entra token.
  if (signedIn) {
    const token = await acquireApiToken();
    if (!token) {
      throw new BrewApiError("サインインを確認できません。サインインし直してください。", 401);
    }
    headers.Authorization = `Bearer ${token}`;
  }
  // Route C sends a token obtained for this single request; it is never cached here.
  if (bearer) headers.Authorization = "Bearer " + bearer;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  signal?.addEventListener("abort", cancel, { once: true });
  if (signal?.aborted) controller.abort();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, 45000);
  let response: Response;
  try {
    response = await fetch(`/api/brew${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers,
      credentials: "same-origin",
      cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (error) {
    if (timedOut) throw new BrewApiError("処理がタイムアウトしました。再送信せず、申請状況を確認してください。", 408);
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
  if (!response.ok) {
    let message = `処理に失敗しました（${response.status}）。時間をおいてもう一度お試しください。`;
    if (response.headers.get("Content-Type")?.includes("application/json")) {
      const error: unknown = await response.json();
      if (error && typeof error === "object" && "detail" in error && typeof error.detail === "string") {
        message = error.detail;
      } else if (response.status === 422) {
        message = "入力内容を確認してください。";
      }
    }
    throw new BrewApiError(message, response.status);
  }
  return response.json() as Promise<T>;
}

export function brewErrorMessage(error: unknown): string {
  return error instanceof BrewApiError
    ? error.message
    : "サーバーに接続できませんでした。接続を確認して再試行してください。";
}

export function brewDate(value?: string): string {
  return value ? new Date(value).toLocaleString("ja-JP") : "—";
}

export const brewStageLabels: Record<BrewStage, string> = {
  start: "本人情報の入力",
  contact: "連絡先の選択",
  verify: "本人確認",
  pending: "承認待ち",
  issuing: "発行処理中",
  approved: "発行済み",
  rejected: "却下",
  expired: "期限切れ",
  locked: "申請ロック",
  failed: "発行状況の確認が必要",
};
