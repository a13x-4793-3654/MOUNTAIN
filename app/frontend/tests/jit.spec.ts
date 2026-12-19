import { expect, Page, test } from "@playwright/test";
import type { JitAdminDefinitions, JitMonitor, JitOverview, JitRequest } from "../src/api/jit";
import { setMsalAccount } from "./helpers/msal";

const ME = "44444444-4444-4444-4444-444444444444";
const ROLE = { id: "11648597-926c-4cf3-9c36-bcebb0ba8dcc", name: "Power Platform Administrator", privileged: true };
const GA = { id: "62e90394-69f5-4237-9190-012177145e10", name: "Global Administrator", privileged: true };
const ELIGIBLE = "55555555-5555-4555-8555-555555555555";
const APPROVERS = "66666666-6666-4666-8666-666666666666";

function request(overrides: Partial<JitRequest> = {}): JitRequest {
  return {
    id: "req-1", definition_id: "def-1", definition_name: "PP 管理者", definition_version: 1, roles: [ROLE],
    requester_oid: "77777777-7777-4777-8777-777777777777", requester_upn: "user@example.test",
    requester_name: "申請 太郎", justification: "環境設定の変更作業", minutes: 60, status: "pending",
    created_at: "2026-09-29T01:00:00Z", approval_deadline: "2099-01-01T00:00:00Z", approval_overdue: false,
    decided_at: null, approver_name: null, approver_upn: null, decision_comment: null, self_approved: false,
    activated_at: null, expires_at: null, end_requested_at: null, end_requested_by_name: null, end_reason: null,
    ended_at: null, failure_code: null, ...overrides,
  };
}

function overview(overrides: Partial<JitOverview> = {}): JitOverview {
  return {
    me: { oid: ME, name: "JIT 管理者", upn: "approver@example.test", is_admin: true, is_approver: true, protected: false },
    limits: { max_minutes: 480, min_minutes: 15, approval_timeout_minutes: 60, step_up_max_age_seconds: 600 },
    definitions: [{
      id: "def-1", version: 1, name: "PP 管理者", description: "Power Platform の管理", attested: true, roles: [ROLE],
      default_minutes: 60, max_minutes: 480, allow_self_approval: true, can_self_approve: true, revoke_sessions: false,
    }],
    my_requests: [request({ id: "mine-1", definition_id: "def-0", definition_name: "閲覧者", requester_oid: ME,
      status: "active", expires_at: "2099-01-01T00:00:00Z", approver_name: "JIT 管理者", self_approved: true })],
    approvals: [request()],
    worker: { healthy: true, heartbeat_at: "2026-09-29T01:00:00Z", last_success_at: "2026-09-29T01:00:00Z",
      last_reconcile_at: null, last_catalog_at: null, policy_ok: true, policy_checked_at: null, policy_error: null,
      last_error_code: null },
    ...overrides,
  };
}

const definitions: JitAdminDefinitions = {
  definitions: [{
    id: "def-1", version: 3, enabled: true, attested: true, attest_error: null, updated_at: "2026-09-29T00:00:00Z",
    updated_by_name: "JIT 管理者",
    content: { name: "PP 管理者", description: "", role_ids: [ROLE.id], eligible_group_id: ELIGIBLE,
      approver_group_id: APPROVERS, exclude_group_ids: [], allow_self_approval: true, revoke_sessions: false,
      enabled: true, default_minutes: 60, max_minutes: 480 },
  }],
  group_names: { [ELIGIBLE]: "SG_JIT_ELIGIBLE", [APPROVERS]: "SG_JIT_APPROVERS" },
  roles: [GA, ROLE],
};

const monitor: JitMonitor = {
  worker: overview().worker,
  alerts: [{ id: "alert-1", at: "2026-09-29T01:00:00Z", kind: "out_of_band_assignment", severity: "critical",
    message: "JIT 以外で「Global Administrator」が割り当てられています", request_id: null, acknowledged_at: null,
    acknowledged_by_name: null }],
  standing: [{ assignment_id: "ra-1", role_id: GA.id, role_name: GA.name, principal_id: "p1", principal_type: "user",
    principal_name: "Break Glass", principal_upn: "bg@example.test", protected: true, status: "baseline",
    first_seen: "2026-09-29T00:00:00Z", last_seen: "2026-09-29T01:00:00Z" }],
  active: [request({ id: "act-1", status: "active", expires_at: "2099-01-01T00:00:00Z", approver_name: "承認 花子" })],
  outbox: { done: 3 },
};

type Call = { method: string; path: string; body: unknown; authorization: string | undefined };

async function setup(page: Page, options: { jitEnabled?: boolean; data?: JitOverview; path?: string } = {}) {
  const calls: Call[] = [];
  const popups: { claims?: string; prompt?: string; scopes: string[] }[] = [];
  await page.route(/^https:\/\//, (route) => route.abort());
  await page.route(/^https?:\/\/[^/]+\/api\//, async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const body = req.postData() ? JSON.parse(req.postData() as string) : undefined;
    if (url.pathname.startsWith("/api/jit")) {
      calls.push({ method: req.method(), path: url.pathname + url.search, body, authorization: req.headers().authorization });
    }
    if (url.pathname === "/api/config") return route.fulfill({ json: {
      auth_enabled: true,
      entra: { tenant_id: "11111111-1111-1111-1111-111111111111", client_id: "22222222-2222-2222-2222-222222222222",
        api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user" },
      sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
      jit: { enabled: options.jitEnabled ?? true, auth_context: "c1" },
    } });
    if (url.pathname === "/api/auth/me") return route.fulfill({ json: {
      id: "u1", display_name: "JIT 管理者", user_principal_name: "approver@example.test", mail: null, status: 0,
      is_admin: false, roles: [], permissions: ["screen.home"], cti_ext_num: null, cti_password: null,
    } });
    if (url.pathname === "/api/auth/login") return route.fulfill({ json: {} });
    if (url.pathname === "/api/jit/overview") return route.fulfill({ json: options.data ?? overview() });
    if (url.pathname === "/api/jit/requests") return route.fulfill({ status: 201, json: { id: "new", status: "approved" } });
    if (url.pathname.endsWith("/approve")) return route.fulfill({ json: { id: "req-1", status: "approved" } });
    if (url.pathname.endsWith("/reject")) return route.fulfill({ json: { id: "req-1", status: "rejected" } });
    if (url.pathname.endsWith("/end")) return route.fulfill({ json: { id: "mine-1", end_reason: "returned" } });
    if (url.pathname === "/api/jit/admin/definitions") {
      if (req.method() === "GET") return route.fulfill({ json: definitions });
      return route.fulfill({ status: 201, json: { id: "def-2", version: 1 } });
    }
    if (url.pathname.startsWith("/api/jit/admin/definitions/")) return route.fulfill({ json: { id: "def-1", version: 4 } });
    if (url.pathname === "/api/jit/admin/monitor") return route.fulfill({ json: monitor });
    if (url.pathname.startsWith("/api/jit/admin/alerts/")) return route.fulfill({ json: { id: "alert-1" } });
    if (url.pathname === "/api/jit/admin/audit") return route.fulfill({ json: {
      total: 1, offset: 0, chain: { ok: true, entries: 1, first_invalid_seq: null },
      items: [{ seq: 1, at: "2026-09-29T00:00:00Z", actor_type: "user", actor_name: "JIT 管理者",
        action: "definition.create", request_id: null, definition_id: "def-1", detail: { version: 1 } }],
    } });
    if (url.pathname === "/api/jit/admin/requests") return route.fulfill({ json: { total: 1, offset: 0, items: [request()] } });
    if (url.pathname === "/api/dashboard") return route.fulfill({ json: {} });
    return route.fulfill({ status: 404, json: { detail: "not part of this test" } });
  });
  await page.goto(options.path ?? "/");
  await setMsalAccount(page);
  await page.evaluate(async () => {
    const { getMsal } = await import("/src/auth/msal.ts");
    const msal = getMsal();
    (window as unknown as { popups: unknown[] }).popups = [];
    msal.acquireTokenPopup = async (request: { claims?: string; prompt?: string; scopes: string[] }) => {
      (window as unknown as { popups: unknown[] }).popups.push(request);
      return { accessToken: "step-up-token", account: msal.getActiveAccount() };
    };
  });
  return { calls, popups: async () => page.evaluate(() => (window as unknown as { popups: typeof popups }).popups) };
}

test("JIT request with passkey step-up and early return", async ({ page }) => {
  const { calls, popups } = await setup(page, { path: "/jit" });
  await expect(page.getByRole("navigation").getByText("特権ロール (JIT)")).toBeVisible();
  await expect(page.getByRole("heading", { name: "特権ロール (JIT)" })).toBeVisible();
  await page.getByRole("button", { name: "申請", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("button", { name: "パスキーで確認して申請" })).toBeDisabled();
  await dialog.getByRole("textbox").fill("Power Platform の環境設定を変更するため");
  await dialog.getByRole("combobox").click();
  await page.getByRole("option", { name: "2 時間" }).click();
  await dialog.getByRole("button", { name: "パスキーで確認して申請" }).click();
  await expect(page.getByText("自己承認しました。")).toBeVisible();
  const post = calls.find((c) => c.method === "POST" && c.path === "/api/jit/requests");
  expect(post?.authorization).toBe("Bearer step-up-token");
  expect(post?.body).toEqual({ definition_id: "def-1", minutes: 120,
    justification: "Power Platform の環境設定を変更するため", self_approve: true });
  const [popup] = await popups();
  expect(popup.prompt).toBe("login");
  expect(JSON.parse(popup.claims ?? "{}")).toEqual({ access_token: { acrs: { essential: true, value: "c1" } } });

  await page.getByRole("button", { name: "早期終了" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "終了する" }).click();
  await expect(page.getByText("終了を受け付けました。")).toBeVisible();
  const end = calls.find((c) => c.path === "/api/jit/requests/mine-1/end");
  expect(end?.authorization).toBe("Bearer browser-test-token");
});

test("approver approves with step-up and rejects with a comment", async ({ page }) => {
  const { calls } = await setup(page, { path: "/jit" });
  await page.getByRole("tab", { name: /承認/ }).click();
  await expect(page.getByText("環境設定の変更作業")).toBeVisible();
  await page.evaluate(async () => {
    const { getMsal } = await import("/src/auth/msal.ts");
    getMsal().acquireTokenPopup = async () => ({ accessToken: "approve-token", account: null });
  });
  await page.getByRole("button", { name: "承認", exact: true }).click();
  await expect(page.getByText("承認しました。")).toBeVisible();
  expect(calls.find((c) => c.path === "/api/jit/requests/req-1/approve")?.authorization).toBe("Bearer approve-token");
  await page.getByRole("button", { name: "却下" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("button", { name: "却下する" })).toBeDisabled();
  await dialog.getByRole("textbox").fill("今回は不要");
  await dialog.getByRole("button", { name: "却下する" }).click();
  await expect(page.getByText("却下しました。")).toBeVisible();
  expect(calls.find((c) => c.path === "/api/jit/requests/req-1/reject")?.body).toEqual({ comment: "今回は不要" });
});

test("administrator creates a definition and reviews monitoring", async ({ page }) => {
  const { calls } = await setup(page, { path: "/jit" });
  await page.getByRole("tab", { name: "定義" }).click();
  await expect(page.getByText("SG_JIT_ELIGIBLE")).toBeVisible();
  await page.getByRole("button", { name: "定義を作成" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("textbox", { name: "名称", exact: true }).fill("グローバル管理者");
  await dialog.getByPlaceholder("ロール名で絞り込み").fill("Global");
  await dialog.getByRole("checkbox", { name: /Global Administrator/ }).check();
  await dialog.getByRole("textbox", { name: "対象グループ（申請できる人）", exact: true }).fill(ELIGIBLE);
  await dialog.getByRole("textbox", { name: "承認者グループ", exact: true }).fill(APPROVERS);
  await dialog.getByRole("switch", { name: /自己承認を許可する/ }).click();
  await dialog.getByRole("button", { name: "パスキーで確認して保存" }).click();
  await expect(page.getByText("定義を保存しました。")).toBeVisible();
  const saved = calls.find((c) => c.method === "POST" && c.path === "/api/jit/admin/definitions");
  expect(saved?.authorization).toBe("Bearer step-up-token");
  expect(saved?.body).toMatchObject({ name: "グローバル管理者", role_ids: [GA.id], eligible_group_id: ELIGIBLE,
    approver_group_id: APPROVERS, allow_self_approval: true, exclude_group_ids: [], max_minutes: 480 });

  await page.getByRole("tab", { name: "監視" }).click();
  await expect(page.getByText("緊急用（維持）")).toBeVisible();
  await page.getByRole("button", { name: "確認済みにする" }).click();
  await expect.poll(() => calls.some((c) => c.path === "/api/jit/admin/alerts/alert-1/ack")).toBe(true);
  await page.getByRole("tab", { name: "履歴・監査" }).click();
  await expect(page.getByText("改ざん検知: 異常なし")).toBeVisible();
});

test("step-up failure is reported and nothing is sent", async ({ page }) => {
  const { calls } = await setup(page, { path: "/jit" });
  await page.evaluate(async () => {
    const { getMsal } = await import("/src/auth/msal.ts");
    getMsal().acquireTokenPopup = async () => { throw new Error("popup closed"); };
  });
  await page.getByRole("button", { name: "申請", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("textbox").fill("Power Platform の環境設定を変更するため");
  await dialog.getByRole("button", { name: "パスキーで確認して申請" }).click();
  await expect(dialog.getByText("再認証に失敗しました。もう一度お試しください。")).toBeVisible();
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("JIT navigation is hidden when disabled", async ({ page }) => {
  await setup(page, { jitEnabled: false });
  await expect(page.getByText("特権ロール (JIT)")).toHaveCount(0);
});

test("non-administrators only see the request tab and worker warnings", async ({ page }) => {
  const base = overview();
  await setup(page, { data: { ...base, me: { ...base.me, is_admin: false, is_approver: false }, approvals: [],
    worker: { ...base.worker, healthy: false, policy_ok: false } }, path: "/jit" });
  await expect(page.getByText("付与ワーカーが応答していません。")).toBeVisible();
  await expect(page.getByText("新しい付与を停止しています。", { exact: false })).toBeVisible();
  await expect(page.getByRole("tab")).toHaveCount(1);
});
