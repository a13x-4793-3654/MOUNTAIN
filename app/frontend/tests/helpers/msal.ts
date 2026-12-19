import { Page } from "@playwright/test";
import type { AccountInfo } from "@azure/msal-browser";

export const testAccount: AccountInfo = {
  homeAccountId: "brew-approver", localAccountId: "44444444-4444-4444-4444-444444444444",
  environment: "login.windows.net", tenantId: "11111111-1111-1111-1111-111111111111",
  username: "approver@example.test", name: "Brew 担当者",
};

// Keep the real MSAL provider/event handling; replace only browser-test identities and tokens.
export async function setMsalAccount(
  page: Page,
  account: AccountInfo = testAccount,
  accounts = [account],
  throughLogin = false,
) {
  await page.evaluate(async ({ account, accounts, throughLogin }) => {
    const modulePath = "/src/auth/msal.ts";
    const { getMsal } = await import(modulePath);
    const msal = getMsal();
    const notify = () => msal.handleRedirectPromise(`#brew-browser-test-${crypto.randomUUID()}`);
    const activate = async () => {
      msal.getAllAccounts = () => accounts;
      msal.getActiveAccount = () => account;
      msal.setActiveAccount(account);
      // MSAL v3 has no active-account-changed event; use its real redirect event lifecycle.
      await notify();
    };
    msal.acquireTokenSilent = async () => ({ accessToken: "browser-test-token" });
    msal.logoutPopup = async () => {
      msal.getAllAccounts = () => [];
      msal.getActiveAccount = () => null;
      msal.setActiveAccount(null);
      await notify();
    };
    if (throughLogin) {
      msal.loginPopup = async () => { await activate(); return { account }; };
    } else {
      await activate();
    }
  }, { account, accounts, throughLogin });
  if (throughLogin) await page.getByRole("button", { name: "Microsoft 365 でサインイン" }).click();
}
