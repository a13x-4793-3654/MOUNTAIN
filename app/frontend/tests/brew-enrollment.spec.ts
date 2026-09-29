import { expect, test, Page } from "@playwright/test";
import type { BrewEnrollment } from "../src/api/brew";
import type { RuntimeConfig } from "../src/auth/runtimeConfig";
import { setMsalAccount, testAccount } from "./helpers/msal";

const config: RuntimeConfig = {
  auth_enabled: true,
  entra: {
    tenant_id: "11111111-1111-1111-1111-111111111111",
    client_id: "22222222-2222-2222-2222-222222222222",
    api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user",
  },
  sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
  brew: { enrollment_enabled: true },
};
const preparation: BrewEnrollment = {
  stage: "preparation", provider: "AU10TIX",
  account: { oid: testAccount.localAccountId, upn: "own-account@example.test", name: "本人の表示名（API）" },
  credential_status: "unknown",
  capabilities: { kyc_start: false, face_check: false, automatic_tap: false },
  requirements: [
    { code: "credential_specification", status: "unconfirmed" },
    { code: "integration_contract", status: "unconfirmed" },
    { code: "pricing", status: "unconfirmed" },
  ],
};
const operations = ["KYC を開始", "Face Check", "自動 TAP を発行"];
const apiUrl = /^https?:\/\/[^/]+\/api\//;

async function mockEnrollment(page: Page, runtime: RuntimeConfig | null = config, mountain = false) {
  const calls: { path: string; method: string; headers: Record<string, string> }[] = [];
  const external: string[] = [];
  let result: { status: number; json: unknown } | null = { status: 200, json: preparation };
  let waiting: Promise<void> | undefined;
  await page.route(/^https:\/\//, (route) => {
    external.push(route.request().url());
    return route.abort();
  });
  await page.route(apiUrl, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push({ path, method: request.method(), headers: request.headers() });
    if (path === "/api/config") {
      return route.fulfill(runtime ? { json: runtime } : { status: 503, json: { detail: "設定を取得できません。" } });
    }
    if (path === "/api/brew/enrollment") {
      const response = result;
      await waiting;
      if (!response) return route.abort("failed");
      return route.fulfill(response);
    }
    if (path === "/api/brew/session") return route.fulfill({ json: { stage: "start" } });
    if (mountain && path === "/api/auth/me") return route.fulfill({ json: {
      id: "mountain-user", display_name: "MOUNTAIN 利用者", user_principal_name: "own-account@example.test",
      mail: null, status: 1, is_admin: false, roles: [], permissions: [],
      cti_ext_num: null, cti_password: null,
    } });
    if (mountain && path === "/api/auth/login") return route.fulfill({ json: {} });
    return route.fulfill({ status: 403, json: { detail: "MOUNTAIN business access is deliberately absent" } });
  });
  return {
    calls, external,
    set: (json: unknown, status = 200) => { result = { status, json }; },
    offline: () => { result = null; },
    hold: () => {
      let release!: () => void;
      waiting = new Promise<void>((resolve) => { release = resolve; });
      return () => { waiting = undefined; release(); };
    },
  };
}

async function signIn(page: Page) {
  await page.goto("/brew/enrollment");
  await expect(page.getByText("Brew 本人確認の事前準備にサインイン", { exact: true })).toBeVisible();
  await setMsalAccount(page);
}

test("enrollment requires Entra sign-in without MOUNTAIN provisioning or approval access", async ({ page }) => {
  const api = await mockEnrollment(page);
  await page.goto("/brew/enrollment");
  await expect(page.getByText("Brew 本人確認の事前準備にサインイン", { exact: true })).toBeVisible();
  await expect(page.getByText("準備情報の確認のみです。", { exact: false })).toBeVisible();
  await expect(page.getByText("Brew 承認グループのアカウントを使用してください")).toHaveCount(0);
  expect(api.calls.every((call) => call.path === "/api/config")).toBeTruthy();
  await setMsalAccount(page, testAccount, [testAccount], true);
  await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toBeVisible();
  expect(api.calls.every((call) => call.path === "/api/config" || call.path === "/api/brew/enrollment")).toBeTruthy();
  expect(api.external).toEqual([]);
});

for (const [label, runtime] of [
  ["feature disabled", { ...config, brew: { enrollment_enabled: false } }],
  ["Entra disabled", { ...config, auth_enabled: false }],
  ["old config without Brew", { ...config, brew: undefined }],
  ["config unavailable", null],
] as const) {
  test(`${label}: direct enrollment URL fails closed without status fetches or sign-in bypass`, async ({ page }) => {
    const api = await mockEnrollment(page, runtime);
    await page.goto("/brew/enrollment");
    await expect(page.getByRole("status")).toContainText("事前準備ポータルは現在無効です。");
    await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "再試行" })).toHaveCount(0);
    expect(api.calls.every((call) => call.path === "/api/config")).toBeTruthy();
    expect(api.external).toEqual([]);
  });
}

test("eligible self account is read-only with unknown credential status, unconfirmed requirements and no paid operations", async ({ page }) => {
  const api = await mockEnrollment(page);
  await signIn(page);
  const account = page.getByRole("region", { name: "ご自身のアカウント" });
  await expect(account).toContainText(preparation.account.name);
  await expect(account).toContainText(preparation.account.upn);
  await expect(account).toContainText(preparation.account.oid);
  await expect(account).not.toContainText(testAccount.name!);
  await expect(page.getByText("準備のみ・要サインイン", { exact: true })).toBeVisible();
  await expect(page.getByText("不明・確認不可", { exact: true })).toBeVisible();
  await expect(page.getByText("未確認", { exact: true })).toHaveCount(3);
  await expect(page.getByRole("region", { name: "証明書（Verified ID）の状態" })).toContainText("本人確認事業者：AU10TIX");
  await expect(page.getByText("本人確認の提供元は 1 社に統一しており", { exact: false })).toBeVisible();
  await expect(page.getByRole("region", { name: "利用開始前に確認が必要な事項" }))
    .toContainText("サブスクリプションが未有効化という意味ではありません");
  await expect(page.getByRole("listitem").filter({ hasText: "将来の初回承認（未提供）" }))
    .toContainText("連続60秒以上");
  await expect(page.getByRole("listitem").filter({ hasText: "将来のルート A（未提供）" }))
    .toContainText("Microsoft Entra のアカウント回復で、AU10TIX の本人確認");
  await expect(page.getByText("未登録", { exact: false })).toHaveCount(0);
  await expect(page.getByRole("textbox")).toHaveCount(0);
  await expect(page.locator('input[type="file"]')).toHaveCount(0);
  for (const operation of operations) {
    const button = page.getByRole("button", { name: operation, exact: true });
    await expect(button).toBeDisabled();
    await expect(button).toHaveAttribute("aria-describedby", /disabled$/);
    await button.evaluate((element: HTMLButtonElement) => element.click());
  }
  await expect(page.getByRole("region", { name: "既存の復旧手順（ルート B）" })).toContainText("電話またはメールのどちらか");
  const count = api.calls.length;
  await page.clock.install();
  await page.clock.fastForward(60_000);
  expect(api.calls).toHaveLength(count);
  const ownCalls = api.calls.filter((call) => call.path === "/api/brew/enrollment");
  expect(ownCalls.length).toBeGreaterThan(0);
  expect(ownCalls.every((call) => call.method === "GET" && call.headers.authorization === "Bearer browser-test-token")).toBeTruthy();
  expect(api.calls.every((call) => call.method === "GET")).toBeTruthy();
  expect(api.external).toEqual([]);
  expect(await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage }))).not.toContain(preparation.account.upn);
});

for (const [status, detail] of [
  [401, "サインインを確認できません。"],
  [403, "Brew 復旧対象グループに所属していません。"],
  [503, "事前準備ポータルは現在利用できません。"],
] as const) {
  test(`${status} response shows an explicit error and allows retry without fabricated account or provider status`, async ({ page }) => {
    const api = await mockEnrollment(page);
    api.set({ detail }, status);
    await signIn(page);
    await expect(page.getByRole("alert")).toContainText(detail);
    await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toHaveCount(0);
    await expect(page.getByText("不明・確認不可", { exact: true })).toHaveCount(0);
    for (const operation of operations) await expect(page.getByRole("button", { name: operation, exact: true })).toHaveCount(0);
    const count = api.calls.length;
    await page.clock.install();
    await page.clock.fastForward(60_000);
    expect(api.calls).toHaveLength(count);
    api.set(preparation);
    await page.getByRole("button", { name: "再試行", exact: true }).click();
    await expect(page.getByText(preparation.account.name, { exact: true })).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(api.calls.every((call) => call.method === "GET")).toBeTruthy();
  });
}

test("network and invalid preparation responses fail closed and can be retried", async ({ page }) => {
  const api = await mockEnrollment(page);
  api.offline();
  await signIn(page);
  await expect(page.getByRole("alert")).toContainText("サーバーに接続できませんでした。");
  api.set({ ...preparation, capabilities: { ...preparation.capabilities, kyc_start: true } });
  await page.getByRole("button", { name: "再試行", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("準備情報の形式を確認できませんでした。");
  await expect(page.getByText(preparation.account.name, { exact: true })).toHaveCount(0);
  api.set(preparation);
  await page.getByRole("button", { name: "再試行", exact: true }).click();
  await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toBeVisible();
});

test("the identity verification partner shown comes from the server, and a missing name is rejected", async ({ page }) => {
  const api = await mockEnrollment(page);
  api.set({ ...preparation, provider: " " });
  await signIn(page);
  await expect(page.getByRole("alert")).toContainText("準備情報の形式を確認できませんでした。");
  await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toHaveCount(0);
  for (const operation of operations) {
    await expect(page.getByRole("button", { name: operation, exact: true })).toHaveCount(0);
  }
  api.set({ ...preparation, provider: "1Kosmos" });
  await page.getByRole("button", { name: "再試行", exact: true }).click();
  await expect(page.getByRole("region", { name: "証明書（Verified ID）の状態" })).toContainText("本人確認事業者：1Kosmos");
  await expect(page.getByRole("listitem").filter({ hasText: "将来の初回登録（未提供）" })).toContainText("1Kosmos で本人確認");
  await expect(page.getByText("AU10TIX", { exact: false })).toHaveCount(0);
  expect(api.calls.every((call) => call.method === "GET")).toBeTruthy();
  expect(api.external).toEqual([]);
});

test("refresh clears previous own-account data while loading and on failure", async ({ page }) => {
  const api = await mockEnrollment(page);
  await signIn(page);
  await expect(page.getByText(preparation.account.name, { exact: true })).toBeVisible();
  api.set({ detail: "サービスが停止しています。" }, 503);
  const release = api.hold();
  await page.getByRole("button", { name: "準備情報を再読み込み" }).click();
  await expect(page.getByText(preparation.account.name, { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "準備情報を再読み込み" })).toBeDisabled();
  release();
  await expect(page.getByRole("alert")).toContainText("サービスが停止しています。");
  await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toHaveCount(0);
  api.set({ ...preparation, account: { ...preparation.account, name: "再取得した表示名" } });
  await page.getByRole("button", { name: "再試行", exact: true }).click();
  await expect(page.getByText("再取得した表示名", { exact: true })).toBeVisible();
  await expect(page.getByText(preparation.account.name, { exact: true })).toHaveCount(0);
});

test("switching the active MSAL identity clears stale data even with the same account list; logout ignores in-flight results", async ({ page }) => {
  const api = await mockEnrollment(page);
  const second = { ...testAccount, homeAccountId: "second-home", localAccountId: "second-oid", username: "second@example.test" };
  const accounts = [testAccount, second];
  await page.goto("/brew/enrollment");
  await expect(page.getByText("Brew 本人確認の事前準備にサインイン", { exact: true })).toBeVisible();
  await setMsalAccount(page, testAccount, accounts);
  await expect(page.getByText(preparation.account.name, { exact: true })).toBeVisible();
  api.set({ ...preparation, account: { oid: second.localAccountId, upn: second.username, name: "別の本人（API）" } });
  const release = api.hold();
  const count = api.calls.length;
  await setMsalAccount(page, second, accounts);
  await expect(page.getByText(preparation.account.name, { exact: true })).toHaveCount(0);
  await expect.poll(() => api.calls.length).toBeGreaterThan(count);
  await page.getByRole("button", { name: "サインアウト", exact: true }).click();
  await expect(page.getByText("Brew 本人確認の事前準備にサインイン", { exact: true })).toBeVisible();
  release();
  await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toHaveCount(0);
  await expect(page.getByText("別の本人（API）", { exact: true })).toHaveCount(0);
  await setMsalAccount(page, second, accounts);
  await expect(page.getByText("別の本人（API）", { exact: true })).toBeVisible();
  await expect(page.getByText(preparation.account.name, { exact: true })).toHaveCount(0);
});

test("a failed sign-out hides and reloads own-account information rather than restoring a stale snapshot", async ({ page }) => {
  const api = await mockEnrollment(page);
  await signIn(page);
  await expect(page.getByText(preparation.account.name, { exact: true })).toBeVisible();
  await page.evaluate(async () => {
    const modulePath = "/src/auth/msal.ts";
    const { getMsal } = await import(modulePath);
    getMsal().logoutPopup = async () => { throw new Error("Test popup failure"); };
  });
  api.set({ detail: "準備情報の再取得に失敗しました。" }, 503);
  await page.getByRole("button", { name: "サインアウト", exact: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: "サインアウトできませんでした。" })).toBeVisible();
  await expect(page.getByRole("alert").filter({ hasText: "準備情報の再取得に失敗しました。" })).toBeVisible();
  await expect(page.getByText(preparation.account.name, { exact: true })).toHaveCount(0);
});

test("enrollment navigation is discoverable from normal login, approval login and public Brew without authentication", async ({ page }) => {
  const api = await mockEnrollment(page);
  for (const path of ["/", "/brew/approvals", "/brew"]) {
    await page.goto(path);
    const link = page.getByRole("link", { name: "本人確認の事前準備", exact: true });
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute("href", "/brew/enrollment");
  }
  await expect(page.getByRole("heading", { name: "アカウントを確認" })).toBeVisible();
  await page.getByRole("link", { name: "本人確認の事前準備", exact: true }).click();
  await expect(page).toHaveURL(/\/brew\/enrollment$/);
  await expect(page.getByText("Brew 本人確認の事前準備にサインイン", { exact: true })).toBeVisible();
  expect(api.calls.every((call) => call.path === "/api/config" || call.path === "/api/brew/session")).toBeTruthy();
  expect(api.calls.every((call) => !call.headers.authorization)).toBeTruthy();
});

test("disabled enrollment navigation is hidden on existing login and Brew surfaces", async ({ page }) => {
  const api = await mockEnrollment(page, { ...config, brew: { enrollment_enabled: false } });
  for (const path of ["/", "/brew/approvals", "/brew"]) {
    await page.goto(path);
    if (path === "/brew") await expect(page.getByRole("heading", { name: "アカウントを確認" })).toBeVisible();
    else await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
    await expect(page.getByRole("link", { name: "本人確認の事前準備", exact: true })).toHaveCount(0);
  }
  expect(api.calls.some((call) => call.path === "/api/brew/enrollment")).toBeFalsy();
});

for (const enabled of [true, false]) {
  test(`MOUNTAIN navigation honors enrollment flag ${enabled} independently of business permissions`, async ({ page }) => {
    const api = await mockEnrollment(page, { ...config, brew: { enrollment_enabled: enabled } }, true);
    await page.goto("/");
    await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
    await setMsalAccount(page);
    await expect(page.getByText("MOUNTAIN 利用者", { exact: true })).toBeVisible();
    const link = page.getByRole("link", { name: "Brew 本人確認の事前準備", exact: true });
    if (!enabled) {
      await expect(link).toHaveCount(0);
      return;
    }
    await expect(link).toBeVisible();
    const count = api.calls.length;
    await link.click();
    await expect(page.getByText("Brew 本人確認の事前準備にサインイン", { exact: true })).toBeVisible();
    await setMsalAccount(page);
    await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toBeVisible();
    expect(api.calls.slice(count).every((call) => call.path === "/api/config" || call.path === "/api/brew/enrollment")).toBeTruthy();
  });
}

test("preparation portal is accessible in a narrow viewport with labeled disabled actions", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 667 });
  await mockEnrollment(page);
  await page.goto("/brew/enrollment");
  await expect(page.getByRole("heading", { name: "Brew 本人確認の事前準備にサインイン" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  await setMsalAccount(page);
  await expect(page.getByRole("heading", { name: "ご自身のアカウント" })).toBeVisible();
  for (const operation of operations) {
    const button = page.getByRole("button", { name: operation, exact: true });
    await button.scrollIntoViewIfNeeded();
    await expect(button).toBeVisible();
    await expect(button).toBeDisabled();
    await expect(button).toHaveAccessibleDescription(/.+/);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  await expect(page.getByRole("navigation", { name: "Brew ナビゲーション" })).toHaveCount(1);
});
