// API 呼び出し用のアクセストークンを取得する。
// 認証が無効（DF既定）の場合は null を返し、Authorization ヘッダを付けない。
import { InteractionRequiredAuthError } from "@azure/msal-browser";
import { getRuntimeConfig } from "./runtimeConfig";
import { getMsal, apiTokenRequest } from "./msal";
import { requestSignIn } from "./session";

const INTERACTION_REQUIRED_CODES = new Set([
  "interaction_required",
  "login_required",
  "consent_required",
  "invalid_grant",
  "no_account_error",
  "token_refresh_required",
]);

function needsInteraction(error: unknown): boolean {
  if (error instanceof InteractionRequiredAuthError) return true;
  if (!error || typeof error !== "object") return false;
  const value = error as { errorCode?: unknown; subError?: unknown };
  return [value.errorCode, value.subError].some(
    (code) => typeof code === "string" && INTERACTION_REQUIRED_CODES.has(code),
  );
}

export async function acquireApiToken(): Promise<string | null> {
  const cfg = getRuntimeConfig();
  if (!cfg.auth_enabled || !cfg.entra.api_scope) return null;
  const msal = getMsal();
  if (!msal) throw requestSignIn();
  const account = msal.getActiveAccount() ?? msal.getAllAccounts()[0];
  if (!account) throw requestSignIn();
  try {
    const r = await msal.acquireTokenSilent({ ...apiTokenRequest(), account });
    return r.accessToken;
  } catch (e) {
    if (needsInteraction(e)) throw requestSignIn();
    throw e;
  }
}
