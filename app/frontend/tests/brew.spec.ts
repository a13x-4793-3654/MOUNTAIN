import { expect, test, Page } from "@playwright/test";
import type { BrewSession } from "../src/api/brew";
import { setMsalAccount } from "./helpers/msal";

const contacts = [
  { id: "registered-mail", kind: "email" as const, label: "r***@example.test" },
  { id: "registered-phone", kind: "phone" as const, label: "*******1234" },
];
const expires = () => new Date(Date.now() + 600000).toISOString();
const apiUrl = /^https?:\/\/[^/]+\/api\//;

async function mockBrew(page: Page, initial: BrewSession = { stage: "start" }, enrollmentEnabled = false) {
  let session = initial;
  let verificationFails = false;
  const calls: { path: string; body: unknown; headers: Record<string, string> }[] = [];
  await page.route(apiUrl, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const body: unknown = request.method() === "POST" ? request.postDataJSON() : undefined;
    calls.push({ path, body, headers: request.headers() });
    if (path === "/api/config" && enrollmentEnabled) return route.fulfill({ json: {
      auth_enabled: true, brew: { enrollment_enabled: true },
      entra: { tenant_id: "", client_id: "", api_scope: "" },
      sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
    } });
    if (!path.startsWith("/api/brew/")) return route.fulfill({ status: 503, json: { detail: "MOUNTAIN unavailable" } });
    if (path.endsWith("/start")) session = { stage: "contact", contacts };
    if (path.endsWith("/send-code")) session = {
      stage: "verify", contacts, contact_label: contacts[0].label, otp_expires_at: expires(),
    };
    if (path.endsWith("/verify")) {
      if (verificationFails) {
        session = { stage: "locked" };
        return route.fulfill({ status: 429, json: { detail: "確認コードの誤入力上限に達しました。" } });
      }
      session = { stage: "pending", request_id: "request-123", expires_at: expires() };
    }
    if (path.endsWith("/reset")) session = { stage: "start" };
    await route.fulfill({ json: session, headers: { "Cache-Control": "no-store" } });
  });
  return {
    calls,
    set: (next: BrewSession) => { session = next; },
    failVerification: () => { verificationFails = true; },
  };
}

test("public recovery works without MOUNTAIN config, tokens, or user permissions", async ({ page }) => {
  const api = await mockBrew(page);
  await page.goto("/brew");
  await expect(page.getByRole("heading", { name: "アカウントを確認" })).toBeVisible();
  await page.getByLabel("ユーザー名（UPN）").fill("recovery@example.test");
  await page.getByRole("textbox", { name: "姓", exact: true }).fill("山田");
  await page.getByRole("textbox", { name: "名", exact: true }).fill("太郎");
  await page.getByRole("button", { name: "登録済みの連絡先を確認" }).click();
  await expect(page.getByRole("heading", { name: "確認コードの送信先" })).toBeVisible();
  await page.getByRole("button", { name: "確認コードを送信", exact: true }).click();
  await page.getByLabel("6 桁の確認コード").fill("123456");
  await page.getByRole("button", { name: "本人確認を完了し、承認を申請" }).click();
  await expect(page.getByRole("heading", { name: "承認待ち" })).toBeVisible();
  api.set({ stage: "approved", request_id: "request-123", tap: "Test-TAP-123", tap_expires_at: expires() });
  await page.getByRole("button", { name: "申請状況を更新" }).click();
  await expect(page.getByLabel("あなたの TAP")).toHaveValue("Test-TAP-123");
  expect(api.calls.every((c) => c.path === "/api/config" || c.path.startsWith("/api/brew/"))).toBeTruthy();
  expect(api.calls.every((c) => !c.headers.authorization)).toBeTruthy();
  expect(api.calls.filter((c) => c.body !== undefined).every((c) => c.headers["x-brew-request"] === "1")).toBeTruthy();
  expect(api.calls.find((c) => c.path.endsWith("/send-code"))?.body).toEqual({ contact_id: "registered-mail" });
  expect(await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage }))).not.toContain("Test-TAP-123");
  await page.getByRole("button", { name: "表示を終了する" }).click();
  await expect(page.getByRole("heading", { name: "アカウントを確認" })).toBeVisible();
  await expect(page.getByLabel("あなたの TAP")).toHaveCount(0);
});

test("an unregistered name part can be left blank, but not both", async ({ page }) => {
  const api = await mockBrew(page);
  await page.goto("/brew");
  await page.getByLabel("ユーザー名（UPN）").fill("single-name@example.test");
  await expect(page.getByText("その欄を空欄のままにしてください", { exact: false })).toBeVisible();
  await page.getByRole("textbox", { name: "名", exact: true }).fill("\u3000");
  await page.getByRole("button", { name: "登録済みの連絡先を確認" }).click();
  await expect(page.getByRole("alert")).toContainText("姓または名を入力してください。");
  expect(api.calls.some((c) => c.path.endsWith("/start"))).toBeFalsy();
  await page.getByRole("textbox", { name: "姓", exact: true }).fill("山田");
  await page.getByRole("button", { name: "登録済みの連絡先を確認" }).click();
  await expect(page.getByRole("heading", { name: "確認コードの送信先" })).toBeVisible();
  expect(api.calls.find((c) => c.path.endsWith("/start"))?.body)
    .toEqual({ upn: "single-name@example.test", given_name: "", surname: "山田" });
});

test("a reloaded verification session can resend only a registered contact", async ({ page }) => {
  const api = await mockBrew(page, {
    stage: "verify", contacts, contact_label: contacts[1].label, otp_expires_at: expires(),
  });
  await page.goto("/brew/");
  await page.getByRole("radio", { name: contacts[1].label }).check();
  await page.getByRole("button", { name: "確認コードを再送信" }).click();
  expect(api.calls.find((c) => c.path.endsWith("/send-code"))?.body).toEqual({ contact_id: "registered-phone" });
});

test("a contact policy change clears the removed selection and explains the code invalidation", async ({ page }) => {
  const api = await mockBrew(page, {
    stage: "verify", contacts, contact_label: contacts[0].label, otp_expires_at: expires(),
  });
  await page.goto("/brew");
  await page.getByRole("radio", { name: contacts[0].label }).check();
  api.set({
    stage: "contact", contacts: [contacts[1]],
    reason: "UPN と同じメールアドレスは確認先に利用できません。別の登録済み連絡先を選択してください。",
  });
  await page.route("**/api/brew/verify", (route) =>
    route.fulfill({ status: 400, json: { detail: "登録済みの連絡先を選択してください。" } }));
  await page.getByLabel("6 桁の確認コード").fill("123456");
  await page.getByRole("button", { name: "本人確認を完了し、承認を申請" }).click();
  await expect(page.getByRole("heading", { name: "確認コードの送信先" })).toBeVisible();
  await expect(page.getByRole("alert").filter({ hasText: "UPN と同じメールアドレス" })).toBeVisible();
  await expect(page.getByRole("radio", { name: `電話：${contacts[1].label}` })).toBeChecked();
  await expect(page.getByRole("radio", { name: contacts[0].label, exact: false })).toHaveCount(0);
  await expect(page.getByLabel("6 桁の確認コード")).toHaveCount(0);
  await page.getByRole("button", { name: "確認コードを送信", exact: true }).click();
  expect(api.calls.find((c) => c.path.endsWith("/send-code"))?.body).toEqual({ contact_id: "registered-phone" });
});

test("a policy change with no remaining contacts disables sending and allows restarting", async ({ page }) => {
  await mockBrew(page, {
    stage: "contact", contacts: [],
    reason: "UPN と同じメールアドレスは確認先に利用できません。別の登録済み連絡先を選択してください。",
  });
  await page.goto("/brew");
  await expect(page.getByRole("alert")).toContainText("UPN");
  await expect(page.getByText("利用できる連絡先がありません。IT 管理者に連絡してください。")).toBeVisible();
  await expect(page.getByRole("button", { name: "確認コードを送信", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "最初の画面に戻る" })).toBeEnabled();
});

test("OTP lockout is visible and does not leave an active verification form", async ({ page }) => {
  const api = await mockBrew(page, {
    stage: "verify", contacts, contact_label: contacts[0].label, otp_expires_at: expires(),
  });
  api.failVerification();
  await page.goto("/brew");
  await page.getByLabel("6 桁の確認コード").fill("000000");
  await page.getByRole("button", { name: "本人確認を完了し、承認を申請" }).click();
  await expect(page.getByRole("heading", { name: "申請ロック" })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("確認コードの誤入力上限");
  await expect(page.getByLabel("6 桁の確認コード")).toHaveCount(0);
});

test("expired TAP is not rendered or copyable", async ({ page }) => {
  await mockBrew(page, {
    stage: "approved", tap: "Expired-Secret", tap_expires_at: new Date(Date.now() - 1000).toISOString(),
  });
  await page.goto("/brew");
  await expect(page.getByText("TAP の有効期限が切れたか", { exact: false })).toBeVisible();
  await expect(page.getByLabel("あなたの TAP")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "TAP をコピー" })).toHaveCount(0);
  expect(await page.content()).not.toContain("Expired-Secret");
});

test("backend failure is shown instead of a usable fallback form", async ({ page }) => {
  await page.route(apiUrl, (route) => route.fulfill({ status: 503, json: { detail: "Brew は現在利用できません。" } }));
  await page.goto("/brew");
  await expect(page.getByRole("alert")).toContainText("Brew は現在利用できません。");
  await expect(page.getByLabel("ユーザー名（UPN）")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "再読み込み", exact: true })).toBeVisible();
});

test("optional enrollment navigation config does not block public recovery when unavailable", async ({ page }) => {
  const api = await mockBrew(page);
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/config", async (route) => {
    await waiting;
    await route.fulfill({ status: 503, json: { detail: "設定を取得できません。" } });
  });
  await page.goto("/brew", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("heading", { name: "アカウントを確認" })).toBeVisible();
  await expect(page.getByRole("link", { name: "本人確認の事前準備", exact: true })).toHaveCount(0);
  expect(api.calls.some((call) => call.path === "/api/brew/session")).toBeTruthy();
  expect(api.calls.every((call) => !call.headers.authorization)).toBeTruthy();
  release();
});

test("a pending applicant resumes in the same browser without entering identity again", async ({ page }) => {
  const api = await mockBrew(page, { stage: "pending", request_id: "request-123", expires_at: expires() });
  await page.goto("/brew");
  await expect(page.getByRole("heading", { name: "承認待ち" })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "承認待ち" })).toBeVisible();
  await expect(page.getByLabel("ユーザー名（UPN）")).toHaveCount(0);
  expect(api.calls.every((call) => call.path === "/api/config" || call.path === "/api/brew/session")).toBeTruthy();
});

test("expired verification permits resend but blocks code submission", async ({ page }) => {
  await mockBrew(page, {
    stage: "verify", contacts, contact_label: contacts[0].label,
    otp_expires_at: new Date(Date.now() - 1000).toISOString(),
  });
  await page.goto("/brew");
  await expect(page.getByLabel("6 桁の確認コード")).toBeDisabled();
  await expect(page.getByRole("button", { name: "本人確認を完了し、承認を申請" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "確認コードを再送信" })).toBeEnabled();
});

test("a reloaded failed delivery is not presented as a successful send", async ({ page }) => {
  await mockBrew(page, {
    stage: "verify", contacts, contact_label: contacts[0].label,
    otp_expires_at: expires(), reason: "確認コードを送信できませんでした。",
  });
  await page.goto("/brew");
  await expect(page.getByRole("alert")).toContainText("確認コードを送信できませんでした。");
  await expect(page.getByText("に確認コードを送信しました。", { exact: false })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "確認コードを再送信" })).toBeEnabled();
});

test("uncertain issuance does not offer an automatic retry or new application", async ({ page }) => {
  await mockBrew(page, { stage: "failed", request_id: "request-123" });
  await page.goto("/brew");
  await expect(page.getByRole("heading", { name: "発行状況の確認が必要" })).toBeVisible();
  await expect(page.getByRole("button", { name: "最初の画面に戻る" })).toHaveCount(0);
});

test("public support fits a narrow viewport and scrolls independently", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 667 });
  await mockBrew(page);
  await page.goto("/brew");
  await expect(page.getByRole("heading", { name: "アカウントを確認" })).toBeVisible();
  const size = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    viewport: window.innerWidth,
    scroller: [...document.querySelectorAll("div")].some((element) =>
      getComputedStyle(element).overflowY === "auto" && element.scrollHeight > element.clientHeight),
  }));
  expect(size.scroll).toBeLessThanOrEqual(size.viewport);
  expect(size.scroller).toBeTruthy();
});

test("login links to recovery; approval sign-in never requests MOUNTAIN user data", async ({ page }) => {
  const calls: string[] = [];
  await page.route(apiUrl, async (route) => {
    const path = new URL(route.request().url()).pathname;
    calls.push(path);
    await route.fulfill({ json: {
      auth_enabled: true,
      entra: {
        tenant_id: "11111111-1111-1111-1111-111111111111",
        client_id: "22222222-2222-2222-2222-222222222222",
        api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user",
      },
      sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
    } });
  });
  await page.goto("/");
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await expect(page.getByRole("link", { name: "パスワード再発行サポート（Brew）" })).toHaveAttribute("href", "/brew");
  await page.goto("/brew/approvals");
  await expect(page.getByText("Brew 承認担当者のサインイン")).toBeVisible();
  expect(calls).not.toContain("/api/auth/me");
  expect(calls).not.toContain("/api/auth/login");
});

test("signed-in Brew approver can decide without accessing MOUNTAIN auth or business APIs", async ({ page }) => {
  const calls: string[] = [];
  const decisions: unknown[] = [];
  let decided = false;
  await page.route(apiUrl, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push(path);
    if (path === "/api/config") {
      return route.fulfill({ json: {
        auth_enabled: true,
        entra: {
          tenant_id: "11111111-1111-1111-1111-111111111111",
          client_id: "22222222-2222-2222-2222-222222222222",
          api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user",
        },
        sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
      } });
    }
    expect(request.headers().authorization).toBe("Bearer browser-test-token");
    const item = {
      request_id: "request-123", upn: "applicant@example.test", display_name: "申請者",
      contact_label: contacts[0].label, requested_at: new Date().toISOString(),
      expires_at: expires(), stage: decided ? "approved" : "pending",
    };
    if (path.endsWith("/decision")) {
      decisions.push(request.postDataJSON());
      decided = true;
      return route.fulfill({ json: { ...item, stage: "approved" } });
    }
    if (path === "/api/brew/approvals") return route.fulfill({ json: { items: [item] } });
    return route.fulfill({ status: 403, json: { detail: "MOUNTAIN permissions deliberately absent" } });
  });
  await page.goto("/brew/approvals");
  await expect(page.getByText("Brew 承認担当者のサインイン")).toBeVisible();
  await setMsalAccount(page);
  await expect(page.getByRole("heading", { name: "Brew の申請・承認" })).toBeVisible();
  await page.getByRole("button", { name: "承認", exact: true }).click();
  await expect(page.getByText("本人と申請内容を確認しましたか", { exact: false })).toBeVisible();
  expect(decisions).toHaveLength(0);
  await page.getByRole("button", { name: "確認して TAP を発行" }).click();
  await expect(page.getByText("発行済み", { exact: true })).toBeVisible();
  expect(decisions).toEqual([{ decision: "approve", reason: "" }]);
  expect(calls.every((path) => path === "/api/config" || path.startsWith("/api/brew/"))).toBeTruthy();
  await expect(page.getByLabel("あなたの TAP")).toHaveCount(0);
});

for (const contact of contacts) {
  test(`enrollment navigation leaves route B ${contact.kind} OTP and human approval usable without sign-in`, async ({ page }) => {
    const api = await mockBrew(page, { stage: "contact", contacts }, true);
    await page.goto("/brew");
    await expect(page.getByRole("link", { name: "本人確認の事前準備", exact: true })).toBeVisible();
    await expect(page.getByText("ユーザー名（UPN）と同じメールアドレスは表示されません。", { exact: false })).toBeVisible();
    await page.getByRole("radio", { name: `${contact.kind === "phone" ? "電話" : "メール"}：${contact.label}` }).check();
    await page.getByRole("button", { name: "確認コードを送信", exact: true }).click();
    await page.getByLabel("6 桁の確認コード").fill("123456");
    await page.getByRole("button", { name: "本人確認を完了し、承認を申請" }).click();
    await expect(page.getByRole("heading", { name: "承認待ち" })).toBeVisible();
    expect(api.calls.find((call) => call.path.endsWith("/send-code"))?.body).toEqual({ contact_id: contact.id });
    expect(api.calls.every((call) => !call.headers.authorization)).toBeTruthy();
    expect(api.calls.every((call) => call.path === "/api/config" || call.path.startsWith("/api/brew/"))).toBeTruthy();
    expect(api.calls.some((call) => call.path === "/api/brew/enrollment")).toBeFalsy();
    await expect(page.getByLabel("あなたの TAP")).toHaveCount(0);
  });
}

const linkedConfig = {
  auth_enabled: true,
  entra: {
    tenant_id: "11111111-1111-1111-1111-111111111111",
    client_id: "22222222-2222-2222-2222-222222222222",
    api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user",
  },
  sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
  brew: { enrollment_enabled: false },
};

test("route C signs in the linked identity account once and issues a TAP after the Verified ID check", async ({ page }) => {
  let session: BrewSession = { stage: "start" };
  const calls: { path: string; headers: Record<string, string>; body: unknown }[] = [];
  await page.route(apiUrl, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push({ path, headers: request.headers(), body: request.method() === "POST" ? request.postDataJSON() : undefined });
    if (path === "/api/config") return route.fulfill({ json: linkedConfig });
    if (!path.startsWith("/api/brew/")) return route.fulfill({ status: 503, json: { detail: "MOUNTAIN unavailable" } });
    if (path.endsWith("/start")) session = {
      stage: "contact", contacts, linked: { status: "available", attempts_left: 3, provider: "1Kosmos" },
    };
    if (path.endsWith("/linked")) session = {
      stage: "contact", contacts, linked: {
        status: "presenting", attempts_left: 2, provider: "1Kosmos", expires_at: expires(),
        qr_code: "data:image/png;base64,iVBORw0KGgo=", url: "openid-vc://?request_uri=https://verifiedid.example.test/r",
      },
    };
    await route.fulfill({ json: session, headers: { "Cache-Control": "no-store" } });
  });
  await page.goto("/brew");
  await page.getByLabel("ユーザー名（UPN）").fill("business@example.test");
  await page.getByRole("textbox", { name: "姓", exact: true }).fill("山田");
  await page.getByRole("button", { name: "登録済みの連絡先を確認" }).click();
  await expect(page.getByRole("heading", { name: "本人確認用アカウントで確認" })).toBeVisible();
  await expect(page.getByText("Verified ID（1Kosmos）と Face Check", { exact: false })).toBeVisible();
  await expect(page.getByRole("heading", { name: "確認コードの送信先" })).toBeVisible();
  expect(calls.every((call) => !call.headers.authorization)).toBeTruthy();
  await page.evaluate(async () => {
    const configPath = "/src/auth/runtimeConfig.ts";
    const msalPath = "/src/auth/msal.ts";
    await (await import(configPath)).loadRuntimeConfig();
    const msal = await (await import(msalPath)).initMsal();
    const record: { scopes?: string[]; prompt?: string; cleared: boolean } = { cleared: false };
    (window as unknown as { brewLinked: typeof record }).brewLinked = record;
    msal.loginPopup = async (request: { scopes: string[]; prompt?: string }) => {
      record.scopes = request.scopes;
      record.prompt = request.prompt;
      return { accessToken: "identity-account-token", account: { homeAccountId: "identity" } };
    };
    msal.clearCache = async () => { record.cleared = true; };
  });
  await page.getByRole("button", { name: "本人確認用アカウントでサインイン", exact: true }).click();
  await expect(page.getByRole("img", { name: "Verified ID を提示するための QR コード" })).toBeVisible();
  await expect(page.getByText("1Kosmos の Verified ID を提示して", { exact: false })).toBeVisible();
  await expect(page.getByRole("link", { name: "このスマートフォンの Authenticator で開く" }))
    .toHaveAttribute("href", /^openid-vc:\/\//);
  const linked = calls.filter((call) => call.path === "/api/brew/linked");
  expect(linked).toHaveLength(1);
  expect(linked[0].headers.authorization).toBe("Bearer identity-account-token");
  expect(linked[0].headers["x-brew-request"]).toBe("1");
  expect(await page.evaluate(() => (window as unknown as { brewLinked: unknown }).brewLinked)).toEqual({
    scopes: [linkedConfig.entra.api_scope], prompt: "login", cleared: true,
  });
  expect(await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage })))
    .not.toContain("identity-account-token");
  session = { stage: "approved", request_id: "request-123", tap: "Linked-TAP-123", tap_expires_at: expires() };
  await expect(page.getByLabel("あなたの TAP")).toHaveValue("Linked-TAP-123", { timeout: 10000 });
  expect(calls.filter((call) => call.path === "/api/brew/linked")).toHaveLength(1);
});

test("route C shows retries and exhaustion, and hides route B without registered contacts", async ({ page }) => {
  const api = await mockBrew(page, {
    stage: "contact", contacts, reason: "Verified ID の確認に失敗しました。", linked: { status: "failed", attempts_left: 1 },
  });
  await page.goto("/brew");
  await expect(page.getByRole("button", { name: "もう一度サインインして確認", exact: true })).toBeVisible();
  await expect(page.getByText("残りの確認回数：1 回", { exact: true })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("Verified ID の確認に失敗しました。");
  api.set({ stage: "contact", contacts: [], linked: { status: "exhausted", attempts_left: 0 } });
  await page.reload();
  await expect(page.getByText("確認回数の上限に達しました", { exact: false }))
    .toContainText("IT 管理者に連絡してください。");
  await expect(page.getByRole("button", { name: "本人確認用アカウントでサインイン", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "もう一度サインインして確認", exact: true })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "確認コードの送信先" })).toHaveCount(0);
  expect(api.calls.some((call) => call.path === "/api/brew/linked")).toBeFalsy();
});

test("route C keeps checking after a slow sign-in request so an issued TAP is still shown", async ({ page }) => {
  let session: BrewSession = { stage: "contact", contacts, linked: { status: "available", attempts_left: 3 } };
  await page.route(apiUrl, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/config") return route.fulfill({ json: linkedConfig });
    if (path.endsWith("/linked")) {
      session = {
        stage: "contact", contacts, linked: {
          status: "presenting", attempts_left: 2, expires_at: expires(),
          qr_code: "data:image/png;base64,iVBORw0KGgo=", url: "openid-vc://?request_uri=https://verifiedid.example.test/r",
        },
      };
      return route.fulfill({ status: 504, json: { detail: "Gateway Timeout" } });
    }
    await route.fulfill({ json: session, headers: { "Cache-Control": "no-store" } });
  });
  await page.goto("/brew");
  await expect(page.getByRole("button", { name: "本人確認用アカウントでサインイン", exact: true })).toBeVisible();
  await page.evaluate(async () => {
    const configPath = "/src/auth/runtimeConfig.ts";
    const msalPath = "/src/auth/msal.ts";
    await (await import(configPath)).loadRuntimeConfig();
    const msal = await (await import(msalPath)).initMsal();
    msal.loginPopup = async () => ({ accessToken: "identity-account-token", account: { homeAccountId: "identity" } });
    msal.clearCache = async () => undefined;
  });
  await page.getByRole("button", { name: "本人確認用アカウントでサインイン", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Gateway Timeout");
  await expect(page.getByRole("img", { name: "Verified ID を提示するための QR コード" })).toBeVisible();
  session = { stage: "approved", request_id: "request-123", tap: "Late-TAP-123", tap_expires_at: expires() };
  await expect(page.getByLabel("あなたの TAP")).toHaveValue("Late-TAP-123", { timeout: 10000 });
});
