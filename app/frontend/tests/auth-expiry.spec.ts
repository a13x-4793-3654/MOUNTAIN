import { expect, Page, test } from "@playwright/test";
import { setMsalAccount, testAccount } from "./helpers/msal";

const dashboard = {
  kpis: {
    contracts_total: 0,
    contracts_delinquent: 0,
    contracts_litigation: 0,
    contracts_active: 0,
    reviews_pending: 0,
    overdue_count: 0,
    overdue_amount: 0,
    lawsuits_active: 0,
    calls_missed: 0,
  },
  tasks: [],
  recent: [],
};

async function setup(page: Page) {
  await page.route(/^https:\/\//, (route) => route.abort());
  await page.route(/^https?:\/\/[^/]+\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/config") return route.fulfill({ json: {
      auth_enabled: true,
      entra: {
        tenant_id: "11111111-1111-1111-1111-111111111111",
        client_id: "22222222-2222-2222-2222-222222222222",
        api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user",
      },
      sip: { wss_url: "", realm: "", stun: "", prefixes: "" },
      cti_provider: "simulator",
    } });
    if (path === "/api/auth/me") return route.fulfill({ json: {
      id: "auth-test-user",
      display_name: "認証テスト",
      user_principal_name: testAccount.username,
      mail: null,
      status: 0,
      is_admin: false,
      roles: [],
      permissions: ["screen.home"],
      cti_ext_num: null,
      cti_password: null,
    } });
    if (path === "/api/auth/login") return route.fulfill({ json: {} });
    if (path === "/api/dashboard") return route.fulfill({ json: dashboard });
    if (path === "/api/test-auth-expired") {
      return route.fulfill({ status: 401, json: { detail: "トークンの有効期限が切れています。" } });
    }
    if (path === "/api/test-unavailable") {
      return route.fulfill({ status: 503, json: { detail: "一時的に利用できません。" } });
    }
    return route.fulfill({ status: 404, json: { detail: "not part of this test" } });
  });
  await page.goto("/");
  await setMsalAccount(page);
  await expect(page.getByRole("navigation").getByText("ホーム", { exact: true })).toBeVisible();
}

async function installSuccessfulLogin(page: Page) {
  await page.evaluate(async (account) => {
    const { getMsal } = await import("/src/auth/msal.ts");
    const msal = getMsal();
    (window as unknown as { reauthLogins: number }).reauthLogins = 0;
    msal.loginPopup = async () => {
      (window as unknown as { reauthLogins: number }).reauthLogins += 1;
      msal.acquireTokenSilent = async () => ({ accessToken: "fresh-browser-token" });
      return { accessToken: "fresh-browser-token", account };
    };
  }, testAccount);
}

test("silent token expiry returns to the sign-in flow", async ({ page }) => {
  await setup(page);
  await installSuccessfulLogin(page);
  await page.evaluate(async () => {
    const { getMsal } = await import("/src/auth/msal.ts");
    const msal = getMsal();
    msal.acquireTokenSilent = async () => {
      throw Object.assign(new Error("login required"), { errorCode: "login_required" });
    };
    const { getJson } = await import("/src/api/client.ts");
    await getJson("/api/auth/me").catch(() => undefined);
  });

  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "サインイン情報を確認できませんでした" })).toHaveCount(0);

  await page.getByRole("button", { name: "Microsoft 365 でサインイン" }).click();
  await expect(page.getByRole("navigation").getByText("ホーム", { exact: true })).toBeVisible();
  await expect.poll(() => page.evaluate(
    () => (window as unknown as { reauthLogins: number }).reauthLogins,
  )).toBe(1);
});

test("an authenticated API 401 returns to sign-in", async ({ page }) => {
  await setup(page);
  await page.evaluate(async () => {
    const { getJson } = await import("/src/api/client.ts");
    await getJson("/api/test-auth-expired").catch(() => undefined);
  });

  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "サインイン情報を確認できませんでした" })).toHaveCount(0);
});

test("a structured authenticated API 401 returns to sign-in", async ({ page }) => {
  await setup(page);
  await page.evaluate(async () => {
    const { authenticatedFetch } = await import("/src/api/client.ts");
    await authenticatedFetch("/api/test-auth-expired").catch(() => undefined);
  });

  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
});

test("a structured API 5xx preserves the response without forcing sign-in", async ({ page }) => {
  await setup(page);
  const status = await page.evaluate(async () => {
    const { authenticatedFetch } = await import("/src/api/client.ts");
    return (await authenticatedFetch("/api/test-unavailable")).status;
  });

  expect(status).toBe(503);
  await expect(page.getByRole("navigation").getByText("ホーム", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toHaveCount(0);
});

test("an API 5xx does not force sign-in", async ({ page }) => {
  await setup(page);
  await page.evaluate(async () => {
    const { getJson } = await import("/src/api/client.ts");
    await getJson("/api/test-unavailable").catch(() => undefined);
  });

  await expect(page.getByRole("navigation").getByText("ホーム", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toHaveCount(0);
});
