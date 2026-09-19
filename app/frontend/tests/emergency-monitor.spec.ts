import { expect, Page, test } from "@playwright/test";
import type { EmergencyMonitorSnapshot } from "../src/api/emergencyMonitor";
import { setMsalAccount, testAccount } from "./helpers/msal";

const snapshot: EmergencyMonitorSnapshot = {
  initialized: true, enabled: true, collection_status: "healthy",
  last_cycle_at: "2026-09-20T01:00:00Z", last_success_at: "2026-09-20T01:00:00Z",
  last_error_code: null, coverage_warning_code: null, coverage_gap_since: null,
  target_user_id: "55555555-5555-4555-8555-555555555555",
  target_upn: "breakglass@example.test", poll_interval_seconds: 300, retention_years: 1,
  coverage: ["interactive_signins", "directory_audits"],
  notifications_enabled: true, sender: "security@example.test",
  recipients: { email: "operator@example.test", teams_email: "channel.example.test@jp.teams.ms" },
  notification_status: "healthy", pending_notifications: 0, failed_notifications: 0,
  oldest_pending_at: null, event_total: 1, notification_total: 1,
  events_offset: 0, notifications_offset: 0, page_size: 25,
  events: [{
    id: "local-event-1", source: "sign_ins", source_id: "graph-signin-1",
    occurred_at: "2026-09-20T00:58:00Z", observed_at: "2026-09-20T01:00:00Z",
    activity: "Sign-in", outcome: "success", actor: "breakglass@example.test",
    ip_address: "192.0.2.1", app_display_name: "Test application",
  }],
  notifications: [{
    id: "notification-1", event_id: "local-event-1", channel: "teams_email",
    recipient: "channel.example.test@jp.teams.ms", status: "accepted", attempts: 1,
    last_attempt_at: "2026-09-20T01:00:02Z", accepted_at: "2026-09-20T01:00:03Z",
    last_error_code: null, next_attempt_at: null, created_at: "2026-09-20T01:00:01Z",
  }],
};

async function mockMonitor(page: Page, admin = true) {
  const calls: { url: string; method: string; authorization: string | undefined }[] = [];
  const external: string[] = [];
  let current = structuredClone(snapshot);
  let status = 200;
  let pending: Promise<void> | undefined;
  await page.route(/^https:\/\//, (route) => {
    external.push(route.request().url());
    return route.abort();
  });
  await page.route(/^https?:\/\/[^/]+\/api\//, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === "/api/config") return route.fulfill({ json: {
      auth_enabled: true,
      entra: {
        tenant_id: "11111111-1111-1111-1111-111111111111",
        client_id: "22222222-2222-2222-2222-222222222222",
        api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user",
      },
      sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
    } });
    if (url.pathname === "/api/auth/me") return route.fulfill({ json: {
      id: "admin-test-user", display_name: "Security Administrator", user_principal_name: "admin@example.test",
      mail: null, status: 0, is_admin: admin, roles: [], permissions: [], cti_ext_num: null, cti_password: null,
    } });
    if (url.pathname === "/api/auth/login") return route.fulfill({ json: {} });
    if (url.pathname === "/api/admin") return route.fulfill({ json: {
      users: [], code_masters: [], deny_list: [], audit: [], notifications: [],
      roles: [], permissions: [], group_role_maps: [],
    } });
    if (url.pathname === "/api/companies") return route.fulfill({ json: { items: [], total: 0 } });
    if (url.pathname === "/api/admin/emergency-monitor") {
      calls.push({ url: request.url(), method: request.method(), authorization: request.headers().authorization });
      const responseStatus = status;
      const responseSnapshot = current;
      await pending;
      if (responseStatus !== 200) return route.fulfill({ status: responseStatus, json: { detail: "unavailable" } });
      const eventsOffset = Number(url.searchParams.get("events_offset"));
      const notificationsOffset = Number(url.searchParams.get("notifications_offset"));
      return route.fulfill({
        headers: { "Cache-Control": "no-store" },
        json: {
          ...responseSnapshot, events_offset: eventsOffset, notifications_offset: notificationsOffset,
          events: responseSnapshot.events.slice(eventsOffset, eventsOffset + 25),
          notifications: responseSnapshot.notifications.slice(notificationsOffset, notificationsOffset + 25),
        },
      });
    }
    return route.fulfill({ status: 404, json: { detail: "not part of this test" } });
  });
  return {
    calls, external,
    set: (changes: Partial<EmergencyMonitorSnapshot>, responseStatus = 200) => {
      current = { ...current, ...changes };
      status = responseStatus;
    },
    hold: () => {
      let release!: () => void;
      pending = new Promise<void>((resolve) => { release = resolve; });
      return () => { pending = undefined; release(); };
    },
  };
}

async function openMonitor(page: Page) {
  await page.goto("/admin");
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await setMsalAccount(page);
  await page.getByRole("tab", { name: "緊急アカウント監視", exact: true }).click();
  await expect(page.getByRole("heading", { name: "緊急アカウント監視", exact: true })).toBeVisible();
}

test("administrator sees separate collection, configuration and honest acceptance history", async ({ page }, testInfo) => {
  const api = await mockMonitor(page);
  await openMonitor(page);
  await expect(page.getByRole("region", { name: "収集状態", exact: true })).toContainText("収集正常");
  const settings = page.getByRole("region", { name: "監視設定", exact: true });
  await expect(settings).toContainText(snapshot.sender!);
  await expect(settings).toContainText(snapshot.recipients.teams_email!);
  await expect(settings).toContainText("300 秒");
  await expect(settings).toContainText("1 年");
  await expect(page.getByRole("table", { name: "監視通知", exact: true })).toContainText("送信受付");
  await expect(page.getByRole("region", { name: "監視通知履歴", exact: true }))
    .toContainText("メール受信・Teams表示の完了は示しません");
  await expect(page.getByText("非対話型サインインや", { exact: false })).toBeVisible();
  await expect(page.getByRole("textbox")).toHaveCount(0);
  expect(api.calls.length).toBeGreaterThan(0);
  expect(api.calls.every((call) => call.method === "GET" && call.authorization === "Bearer browser-test-token")).toBeTruthy();
  expect(api.external).toEqual([]);
  expect(await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage })))
    .not.toContain(snapshot.target_upn);
  const monitor = page.getByRole("region", { name: "緊急アカウント監視", exact: true });
  expect(await monitor.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBeTruthy();
  const summaryRight = await settings.evaluate((element) => element.getBoundingClientRect().right);
  expect(summaryRight).toBeLessThanOrEqual(page.viewportSize()!.width);
  await page.screenshot({ path: testInfo.outputPath("monitor-admin.png"), fullPage: true });
});

test("disabled or missing monitor never appears healthy", async ({ page }) => {
  const api = await mockMonitor(page);
  api.set({
    initialized: false, enabled: false, collection_status: "disabled", last_success_at: null,
    notification_status: "disabled", notifications_enabled: false, events: [], notifications: [],
    event_total: 0, notification_total: 0,
  });
  await openMonitor(page);
  await expect(page.getByText("監視用データベースは未初期化です。", { exact: false })).toBeVisible();
  await expect(page.getByRole("region", { name: "収集状態", exact: true })).toContainText("監視無効");
  await expect(page.getByText("収集正常", { exact: true })).toHaveCount(0);
});

test("failed auto-refresh clears previous healthy data and explicit retry recovers stale state", async ({ page }) => {
  const api = await mockMonitor(page);
  await page.clock.install();
  await openMonitor(page);
  await expect(page.getByText("収集正常", { exact: true })).toBeVisible();
  api.set({}, 503);
  await page.clock.fastForward(30_000);
  await expect(page.getByText("監視状態を取得できません。正常とは判定できません。", { exact: false })).toBeVisible();
  await expect(page.getByText("収集正常", { exact: true })).toHaveCount(0);
  api.set({
    collection_status: "stale", notification_status: "degraded", failed_notifications: 1,
    last_error_code: "graph_unavailable",
    notifications: [{ ...snapshot.notifications[0], status: "retrying", last_error_code: "delivery_outcome_unknown" }],
  });
  await page.getByRole("button", { name: "監視状態を更新" }).click();
  await expect(page.getByText("収集結果が古い", { exact: true })).toBeVisible();
  await expect(page.getByText("通知要確認", { exact: true })).toBeVisible();
  await expect(page.getByRole("table", { name: "監視通知", exact: true })).toContainText("再試行待ち");
});

test("an unresponsive status API times out instead of leaving the previous healthy state indefinitely", async ({ page }) => {
  const api = await mockMonitor(page);
  await page.clock.install();
  await openMonitor(page);
  await expect(page.getByText("収集正常", { exact: true })).toBeVisible();
  const count = api.calls.length;
  const release = api.hold();
  try {
    await page.clock.fastForward(30_000);
    await expect.poll(() => api.calls.length).toBeGreaterThan(count);
    await page.clock.fastForward(15_001);
    await expect(page.getByText("監視状態の取得がタイムアウトしました。", { exact: false })).toBeVisible();
    await expect(page.getByText("収集正常", { exact: true })).toHaveCount(0);
  } finally {
    release();
  }
});

test("both histories paginate independently and render event text without HTML execution", async ({ page }) => {
  const api = await mockMonitor(page);
  const unsafe = '<img src=x onerror="window.monitorExecuted=true">';
  api.set({
    event_total: 26, notification_total: 26,
    events: Array.from({ length: 26 }, (_, i) => ({
      ...snapshot.events[0], id: `event-${i}`, activity: i === 0 ? unsafe : `Activity ${i}`,
    })),
    notifications: Array.from({ length: 26 }, (_, i) => ({
      ...snapshot.notifications[0], id: `notification-${i}`, event_id: `event-${i}`,
    })),
  });
  await openMonitor(page);
  await expect(page.getByRole("table", { name: "監視イベント", exact: true })).toContainText(unsafe);
  expect(await page.evaluate(() => Object.hasOwn(window, "monitorExecuted"))).toBeFalsy();
  await page.getByRole("button", { name: "イベントの次へ" }).click();
  await expect(page.getByRole("table", { name: "監視イベント", exact: true })).toContainText("Activity 25");
  await expect(page.getByRole("table", { name: "監視通知", exact: true })).toContainText("event-0");
  await page.getByRole("button", { name: "通知の次へ" }).click();
  await expect(page.getByRole("table", { name: "監視通知", exact: true })).not.toContainText("event-0");
  expect(new URL(api.calls.at(-1)!.url).searchParams.get("events_offset")).toBe("25");
  expect(new URL(api.calls.at(-1)!.url).searchParams.get("notifications_offset")).toBe("25");
});

test("non-administrator cannot open the monitor view or request its data", async ({ page }) => {
  const api = await mockMonitor(page, false);
  await page.goto("/admin");
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await setMsalAccount(page);
  await expect(page.getByRole("heading", { name: "この画面を表示する権限がありません" })).toBeVisible();
  await expect(page.getByRole("tab", { name: "緊急アカウント監視" })).toHaveCount(0);
  expect(api.calls).toEqual([]);
});

test("historical coverage warning remains visible independently of current collection recovery", async ({ page }) => {
  const api = await mockMonitor(page);
  api.set({ coverage_warning_code: "directory_audits_coverage_unverified", coverage_gap_since: "2026-09-18T00:00:00Z" });
  await openMonitor(page);
  await expect(page.getByText("収集正常", { exact: true })).toBeVisible();
  await expect(page.getByText("過去の収集範囲に未確認の期間があります。", { exact: false })).toBeVisible();
});

test("active identity change clears history immediately and discards an old in-flight response", async ({ page }) => {
  const api = await mockMonitor(page);
  await openMonitor(page);
  const other = {
    ...testAccount, homeAccountId: "different-user", localAccountId: "66666666-6666-4666-8666-666666666666",
    username: "ordinary-user@example.test",
  };
  const accounts = [testAccount, other];
  await setMsalAccount(page, testAccount, accounts);
  const settings = page.getByRole("region", { name: "監視設定", exact: true });
  await expect(settings).toContainText(snapshot.target_upn!);
  const count = api.calls.length;
  const release = api.hold();
  try {
    await page.getByRole("button", { name: "監視状態を更新" }).click();
    await expect.poll(() => api.calls.length).toBeGreaterThan(count);
    api.set({}, 403);
    await setMsalAccount(page, other, accounts);
    await expect(page.getByRole("table", { name: "監視イベント", exact: true })).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByText("監視状態を取得できません。正常とは判定できません。", { exact: false })).toBeVisible();
  await expect(page.getByText(snapshot.target_upn!, { exact: true })).toHaveCount(0);
});
