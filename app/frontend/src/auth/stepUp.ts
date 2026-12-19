// パスキーでの再認証（Microsoft Entra の認証コンテキスト）。
// 条件付きアクセスが「フィッシング耐性のある認証」と「毎回のサインイン」を要求し、
// 発行されたトークンの acrs クレームをサーバーとワーカーの双方が検証する。
import { BrowserAuthError, InteractionRequiredAuthError } from "@azure/msal-browser";
import { getMsal } from "./msal";
import { getRuntimeConfig } from "./runtimeConfig";

export class StepUpError extends Error {}

export async function acquireStepUpToken(): Promise<string> {
  const cfg = getRuntimeConfig();
  const msal = getMsal();
  const context = cfg.jit?.auth_context;
  if (!msal || !cfg.entra.api_scope || !context) {
    throw new StepUpError("再認証を開始できません。画面を再読み込みしてください。");
  }
  const account = msal.getActiveAccount() ?? msal.getAllAccounts()[0];
  const claims = JSON.stringify({ access_token: { acrs: { essential: true, value: context } } });
  try {
    const result = await msal.acquireTokenPopup({
      scopes: [cfg.entra.api_scope],
      account: account ?? undefined,
      loginHint: account?.username,
      claims,
      prompt: "login",
    });
    if (result.account) msal.setActiveAccount(result.account);
    return result.accessToken;
  } catch (e) {
    if (e instanceof BrowserAuthError && e.errorCode === "user_cancelled") {
      throw new StepUpError("再認証がキャンセルされました。");
    }
    if (e instanceof BrowserAuthError && e.errorCode === "popup_window_error") {
      throw new StepUpError("ポップアップがブロックされました。ブラウザでポップアップを許可してください。");
    }
    if (e instanceof InteractionRequiredAuthError) {
      throw new StepUpError("パスキーでの再認証を完了できませんでした。");
    }
    throw new StepUpError("再認証に失敗しました。もう一度お試しください。");
  }
}
