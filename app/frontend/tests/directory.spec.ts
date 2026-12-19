import { expect, Page, Route, test } from "@playwright/test";
import type {
  ApprovalRequest, ApprovalReview, ApprovalStatus, AttributeChange, ChangeOwnPassword, DirectoryAttribute, DirectoryStatus, Operation, RenameUser, ResetPassword, UpdateAttributes, UserDetail,
} from "../src/api/directory";
import {
  attributeChange, attributeReadonlyReason, isDn, validateAttribute, validateEdit, validateOwnPassword,
} from "../src/api/directoryValidation";
import { base64ToSid, directoryEditForConnector, directoryUserForEditor, sidToBase64 } from "../src/api/directoryValues";
import type { CloudRecoveryResult } from "../src/api/cloudRecovery";

const firstId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const secondId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const actorId = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const historyId = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
const ownId = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const primaryDc = "dc01.example.test";
const secondaryDc = "dc02.example.test";
const initialVersion = `dv1.cHJpbWFyeS1zbmFwc2hvdA.${"A".repeat(43)}`;
const nextVersion = `dv1.dXBkYXRlZC1zbmFwc2hvdA.${"B".repeat(43)}`;
const secondaryVersion = `dv1.c2Vjb25kYXJ5LXNuYXBzaG90.${"C".repeat(43)}`;
const apiUrl = /^https?:\/\/[^/]+\/api\//;
function attribute(name: string, extra: Partial<DirectoryAttribute> = {}): DirectoryAttribute {
  return {
    name, syntax: "text", single_valued: true, writable: true, required: false,
    range_lower: null, range_upper: null, values: [], value_state: "absent",
    special_action: null, readonly_reason: null, security_descriptor_flags: null, ...extra,
  };
}
function user(id = firstId): UserDetail {
  return {
    id, dn: `CN=${id === firstId ? "Alice" : "Bob"},OU=People,DC=example,DC=test`,
    account_name: id === firstId ? "alice" : "bob",
    display_name: id === firstId ? "Alice Example" : "Bob Example",
    user_principal_name: id === firstId ? "alice@example.test" : "bob@example.test",
    version: initialVersion, domain_controller: primaryDc,
    attributes: [
      attribute("displayName", { values: [id === firstId ? "Alice Example" : "Bob Example"], value_state: "present", range_upper: 256 }),
      attribute("description", { values: ["Original description"], value_state: "present", single_valued: false }),
      attribute("accountExpires", { syntax: "large_integer", values: ["9223372036854775807"], value_state: "present" }),
      attribute("proxyAddresses", { single_valued: false, values: ["SMTP:alice@example.test", "smtp:alias@example.test"], value_state: "present" }),
      attribute("thumbnailPhoto", { syntax: "binary", values: ["AP8="], value_state: "present" }),
      attribute("nTSecurityDescriptor", { syntax: "security_descriptor", values: ["AQID"], value_state: "present", security_descriptor_flags: 4 }),
      attribute("memberOf", { writable: false, syntax: "dn", single_valued: false,
        values: ["CN=Staff,DC=example,DC=test"], value_state: "present", readonly_reason: "グループ所属のバックリンクは読み取り専用です。" }),
      attribute("objectGUID", { syntax: "binary", writable: false, values: ["AQIDBA=="], value_state: "present",
        readonly_reason: "システム属性は変更できません。" }),
      attribute("unicodePwd", { syntax: "binary", value_state: "write_only",
        values: ["Never-display-current-password"], special_action: "password" }),
      attribute("distinguishedName", { syntax: "dn", special_action: "move", writable: false }),
      attribute("cn", { special_action: "rename", writable: false }),
      attribute("privateAttribute", { value_state: "write_only", values: ["Never-display-private-value"] }),
      attribute("schemaExtensionField", { single_valued: false }),
    ],
  };
}
type MutationBody = UpdateAttributes | ResetPassword | RenameUser | ChangeOwnPassword;
interface WriteCall { path: string; body: MutationBody; headers: Record<string, string> }
interface MockOptions {
  admin?: boolean;
  operator?: boolean;
  userStatus?: number;
  ownUserId?: string;
  selfError?: number;
  selfService?: boolean;
  auth?: boolean;
  status?: DirectoryStatus;
  statusError?: number;
  outcome?: Operation["status"];
  operationCode?: string;
  reject?: number;
  abortWrite?: boolean;
  operationMissing?: boolean;
  delayDetail?: boolean;
  delayWrite?: boolean;
}
async function mockDirectory(page: Page, options: MockOptions = {}) {
  const calls: string[] = [];
  const directoryHeaders: Record<string, string>[] = [];
  const writes: WriteCall[] = [];
  const queryCalls: string[] = [];
  const detailVersions: string[] = [];
  let current = user();
  let status: DirectoryStatus = options.status ?? {
    enabled: true, available: true, message: "テスト用コネクター",
    active_domain_controller: primaryDc, failover_enabled: true, degraded: false, protocol_version: 2,
  };
  let rejection = options.reject;
  let outcome = options.outcome ?? "succeeded";
  let heldDetail: Route | undefined;
  let heldWrite: Route | undefined;
  let heldSearch: Route | undefined;
  let lastOperation: Operation | undefined;
  let lastApproval: ApprovalRequest | undefined;
  const makeOperation = (id: string, action: Operation["action"], target: string): Operation => ({
    operation_id: id, user_id: target, actor_id: actorId, action, status: outcome,
    attribute_names: action === "attributes" ? ["displayName"] : action === "password" ? ["unicodePwd"] : ["distinguishedName"],
    started_at: "2026-09-17T04:00:00Z", completed_at: outcome === "pending" ? null : "2026-09-17T04:00:01Z",
    code: options.operationCode ?? (outcome === "failed" ? "provider_denied" : null), message: `Provider outcome: ${outcome}`,
    domain_controller: current.domain_controller,
  });
  await page.route(apiUrl, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path === "/api/directory/cloud-recovery/config") return route.fulfill({ json: {
      enabled: false, password_enabled: false, tap_minutes: 60,
    } });
    calls.push(path);
    if (path === "/api/config") return route.fulfill({ json: {
      auth_enabled: options.auth ?? false,
      entra: { tenant_id: "11111111-1111-1111-1111-111111111111", client_id: "22222222-2222-2222-2222-222222222222",
        api_scope: "api://33333333-3333-3333-3333-333333333333/access_as_user" },
      sip: { wss_url: "", realm: "", stun: "", prefixes: "" }, cti_provider: "simulator",
    } });
    if (path === "/api/auth/me") return route.fulfill({ json: {
      id: actorId, display_name: "Directory Admin", user_principal_name: "admin@example.test", mail: null,
      is_admin: options.admin ?? true, status: options.userStatus ?? 0, permissions: ["screen.home"], cti_ext_num: null, cti_password: null,
      roles: (options.operator ?? options.admin ?? true) ? ["directory_operator"] : [],
    } });
    if (path === "/api/auth/login") return route.fulfill({ json: {} });
    if (path === "/api/cti/presence") return route.fulfill({ json: { status: "available" } });
    if (path === "/api/cti/active") return route.fulfill({ json: { active: null } });
    if (!path.startsWith("/api/directory")) return route.fulfill({ json: { items: [], active: null, status: "available" } });
    directoryHeaders.push(request.headers());
    if (path === "/api/directory/access") return route.fulfill({ json: {
      enabled: status.enabled, can_self_service: options.selfService ?? status.enabled,
      is_operator: options.operator ?? options.admin ?? true, can_approve: options.admin ?? true,
    } });
    if (path === "/api/directory/self") {
      if (options.selfError) return route.fulfill({ status: options.selfError, json: { detail: "本人のオンプレミス SID を照合できません。クラウド専用または未対応の状態です。" } });
      const { attributes, ...self } = user(options.ownUserId ?? ownId);
      return route.fulfill({ json: self });
    }
    if (path === "/api/directory/status") {
      if (options.statusError) return route.fulfill({ status: options.statusError,
        json: { detail: options.statusError === 503 ? "開発用認証では Directory API は利用できません。" : "権限がありません。" } });
      return route.fulfill({ json: status });
    }
    if (path === "/api/directory/users") {
      queryCalls.push(url.search);
      if (url.searchParams.get("q") === "slow") { heldSearch = route; return; }
      const next = url.searchParams.get("cursor");
      return route.fulfill({ json: { items: next || url.searchParams.get("q") === "bob" ? [user(secondId)] : [current, user(secondId)],
        next_cursor: next ? null : "opaque-user-cursor" } });
    }
    if (request.method() === "POST") {
      const body: MutationBody = request.postDataJSON();
      writes.push({ path, body, headers: request.headers() });
      if (path.endsWith("/approvals")) {
        lastApproval = approval(body.operation_id, "changes" in body ? body.changes : []);
        if (options.abortWrite) return route.abort("connectionreset");
        return route.fulfill({ json: lastApproval });
      }
      const action = path === "/api/directory/self/password" ? "password_change"
        : path.endsWith("/password") ? "password" : path.endsWith("/rename") ? "rename" : "attributes";
      const target = action === "password_change" ? options.ownUserId ?? ownId : path.includes(secondId) ? secondId : firstId;
      lastOperation = makeOperation(body.operation_id, action, target);
      if (options.delayWrite) { heldWrite = route; return; }
      if (options.abortWrite) return route.abort("connectionreset");
      if (rejection) return route.fulfill({ status: rejection,
        json: { detail: rejection === 409 ? "DC または現在のバージョンは変更されています。" :
          [{ loc: ["body", "new_password"], msg: "入力内容を確認してください。", input: "DO-NOT-DISPLAY-INPUT" }] } });
      if (outcome === "succeeded" && target === firstId) {
        current = { ...current, version: nextVersion };
        if ("changes" in body) current = { ...current, attributes: current.attributes.map((item) => {
          const change = body.changes.find((entry) => entry.name === item.name);
          return change ? { ...item, values: change.values } : item;
        }) };
      }
      return route.fulfill({ json: action === "password" ? {
        operation: lastOperation, password_reveal_available: outcome === "succeeded", reveal_expires_at: "2099-01-01T00:00:00Z",
      } : lastOperation });
    }
    if (path === `/api/directory/users/${firstId}`) {
      if (options.delayDetail) { heldDetail = route; return; }
      detailVersions.push(current.version);
      return route.fulfill({ json: current });
    }
    if (path === `/api/directory/users/${secondId}`) return route.fulfill({ json: user(secondId) });
    if (path === "/api/directory/operations") {
      queryCalls.push(url.search);
      const next = url.searchParams.get("cursor");
      const target = url.searchParams.get("user_id") || firstId;
      return route.fulfill({ json: {
        items: next ? [] : lastOperation && lastOperation.user_id === target ? [lastOperation] : [makeOperation(historyId, "attributes", target)],
        next_cursor: next ? null : "opaque-history-cursor",
      } });
    }
    if (path.startsWith("/api/directory/approvals/") && lastApproval) return route.fulfill({ json: lastApproval });
    if (path.startsWith("/api/directory/operations/") || path.startsWith("/api/directory/self/operations/")) {
      if (options.operationMissing) return route.fulfill({ status: 404, json: { detail: "操作 ID は未検出です。" } });
      if (lastOperation) { lastOperation = { ...lastOperation, status: outcome }; return route.fulfill({ json: lastOperation }); }
      return route.fulfill({ json: makeOperation(historyId, "attributes", firstId) });
    }
    return route.fulfill({ status: 404, json: { detail: "テスト対象外の API" } });
  });
  return {
    calls, writes, queryCalls, directoryHeaders, detailVersions,
    setOutcome: (value: Operation["status"]) => { outcome = value; },
    setRejection: (value: number | undefined) => { rejection = value; },
    switchDc: () => {
      status = { ...status, active_domain_controller: secondaryDc, degraded: true, message: "予備 DC を使用しています。" };
      current = { ...current, version: secondaryVersion, domain_controller: secondaryDc };
    },
    releaseDetail: async () => { if (heldDetail) await heldDetail.fulfill({ json: current }); },
    releaseSearch: async () => { if (heldSearch) await heldSearch.fulfill({ json: { items: [current], next_cursor: null } }); },
    releaseWrite: async () => { if (heldWrite && lastOperation) await heldWrite.fulfill({ json: lastOperation }); },
  };
}
async function selectAlice(page: Page) {
  await page.goto("/directory");
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(firstId);
}
async function mockCloudRecovery(page: Page, options: {
  passwordEnabled?: boolean; abortStart?: boolean; abortReveal?: boolean;
} = {}) {
  await mockDirectory(page);
  const starts: { operation_id: string; expected_version: string; confirmed: boolean; kind: "password" | "tap" }[] = [];
  let operation: CloudRecoveryResult | undefined;
  let reveals = 0;
  await page.route(/\/api\/directory\/(?:cloud-recovery\/|users\/[^/]+\/cloud-recovery$)/, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/config")) return route.fulfill({ json: {
      enabled: true, password_enabled: options.passwordEnabled ?? true, tap_minutes: 60,
    } });
    if (path.endsWith("/reveal")) {
      reveals++;
      if (options.abortReveal) return route.abort("connectionreset");
      return route.fulfill({ json: {
        operation_id: operation?.operation_id, kind: operation?.kind, value: "Fixture-Recovery+123",
      } });
    }
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      starts.push(body);
      const state = options.abortStart ? "unknown" : body.kind === "tap" ? "succeeded" : "pending";
      operation = {
        operation_id: body.operation_id, user_id: firstId, kind: body.kind, state,
        message: state === "pending" ? "Entra の処理は保留中" : state === "unknown" ? "変更結果が不明" : "Entra の処理完了",
        expires_at: new Date(Date.now() + 900000).toISOString(),
        reveal_available: state === "succeeded", consumed: false,
      };
      if (options.abortStart) return route.abort("connectionreset");
    }
    return route.fulfill({ json: operation });
  });
  return {
    starts, reveals: () => reveals,
    finish: () => {
      if (operation) operation = { ...operation, state: "succeeded", message: "Entra の処理完了", reveal_available: true };
    },
  };
}
async function confirmCloudRecovery(page: Page, kind: "password" | "tap") {
  await page.getByRole("button", {
    name: kind === "tap" ? "TAP を発行" : "Entra / AD パスワードをリセット", exact: true,
  }).click();
  await page.getByRole("checkbox", { name: "権限者として本人・対象・安全な受け渡し方法を確認しました" }).check();
  await page.getByRole("button", {
    name: kind === "tap" ? "確認してTAP を発行" : "確認してパスワードを再設定", exact: true,
  }).click();
}
async function reviewDescription(page: Page) {
  await page.getByLabel("description 値 1", { exact: true }).fill("Reviewed change");
  await page.getByRole("button", { name: "属性の変更内容を確認", exact: true }).click();
  await page.getByRole("checkbox", { name: "対象・変更内容・クリアする値を確認しました" }).check();
}
async function confirmAttributes(page: Page) {
  await page.getByRole("button", { name: "属性の変更内容を確認", exact: true }).click();
  await page.getByRole("checkbox", { name: "対象・変更内容・クリアする値を確認しました" }).check();
  await page.getByRole("button", { name: /^(確認して AD に保存|確認して変更を申請)$/ }).click();
}
function approval(id = historyId, changes: AttributeChange[] = [{ name: "nTSecurityDescriptor", values: ["BAUG"], security_descriptor_flags: 4 }]): ApprovalRequest {
  const { version, attributes, domain_controller, ...target } = user();
  return {
    id, user: target, requested_by: actorId, requested_by_name: "Directory Admin",
    approved_by: null, approved_by_name: null, requested_at: "2026-09-17T04:00:00Z",
    expires_at: "2099-01-01T00:00:00Z", approved_at: null, completed_at: null,
    status: "pending", changes, reason: "Synthetic request", message: "申請は承認待ちです。AD 更新は未実行です。",
    domain_controller: primaryDc, operation: null,
  };
}

async function mockForwardOnlyPaging(page: Page, resource: "users" | "operations",
  failure?: { status: number; message: string }) {
  const requests: { cursor: string | null; q: string | null }[] = [];
  let search = 0;
  let newest = 0;
  await page.route(`**/api/directory/${resource}?*`, async (route) => {
    const query = new URL(route.request().url()).searchParams;
    const cursor = query.get("cursor");
    requests.push({ cursor, q: query.get("q") });
    let index = 0;
    if (!cursor) { search++; newest = 0; }
    else {
      if (failure) return route.fulfill({ status: failure.status, json: { detail: failure.message } });
      const match = /^cursor-(\d+)-(\d+)$/.exec(cursor);
      if (!match || Number(match[1]) !== search || Number(match[2]) < newest) {
        return route.fulfill({ status: 409, json: { detail: "継続カーソルは消費済みです。検索を最初からやり直してください。" } });
      }
      index = Number(match[2]);
      newest = index;
    }
    await route.fulfill({ json: {
      items: resource === "users" ? [{
        ...user(), display_name: `Paged user ${index + 1}`, account_name: `page-${index + 1}`,
      }] : [],
      next_cursor: index < 4 ? `cursor-${search}-${index + 1}` : null,
    } });
  });
  return requests;
}

test("directory route and navigation exclude ordinary nonoperators while self service remains available", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false });
  await page.goto("/directory");
  await expect(page.getByText("この画面を表示する権限がありません")).toBeVisible();
  await expect(page.locator("nav").getByText("Active Directory", { exact: true })).toHaveCount(0);
  expect(api.calls.filter((path) => path.startsWith("/api/directory"))).toEqual([]);
});

test("directory stays behind sign-in and sends the signed-in token for reads and writes", async ({ page }) => {
  const api = await mockDirectory(page, { auth: true });
  await page.goto("/directory");
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  expect(api.calls.filter((path) => path.startsWith("/api/directory"))).toEqual([]);
  await page.evaluate(async () => {
    const modulePath = "/src/auth/msal.ts";
    const { getMsal } = await import(modulePath);
    const msal = getMsal();
    const account = {
      homeAccountId: "directory-admin", localAccountId: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
      environment: "login.windows.net", tenantId: "11111111-1111-1111-1111-111111111111",
      username: "admin@example.test", name: "Directory Admin",
    };
    msal.getAllAccounts = () => [account];
    msal.getActiveAccount = () => account;
    msal.acquireTokenSilent = async () => ({ accessToken: "directory-test-token" });
    await msal.handleRedirectPromise("#directory-browser-test");
  });
  await expect(page.locator("nav").getByText("Active Directory", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  expect(api.writes[0].headers.authorization).toBe("Bearer directory-test-token");
  expect(api.directoryHeaders.every((headers) => headers.authorization === "Bearer directory-test-token")).toBe(true);
});

test("disabled configuration has no fake users or directory calls beyond status", async ({ page }) => {
  const api = await mockDirectory(page, { status: { enabled: false, available: false, message: "コネクターのセットアップが必要です。" } });
  await page.goto("/directory");
  await expect(page.getByRole("heading", { name: "Active Directory の変更処理は停止中です" })).toBeVisible();
  await expect(page.getByText("コネクターのセットアップが必要です。")).toBeVisible();
  await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toHaveCount(0);
  expect(api.calls.filter((path) => path.startsWith("/api/directory/") && !path.endsWith("/status") && !path.endsWith("/access"))).toEqual([]);
});

test("development 503 is a useful error without repeated retries", async ({ page }) => {
  const api = await mockDirectory(page, { statusError: 503 });
  await page.goto("/directory");
  await expect(page.getByRole("alert")).toContainText("開発用認証では Directory API は利用できません。");
  const count = api.calls.filter((path) => path.endsWith("/directory/status")).length;
  await page.waitForTimeout(1200);
  expect(api.calls.filter((path) => path.endsWith("/directory/status"))).toHaveLength(count);
  await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toHaveCount(0);
});

test("enabled but unavailable connector prevents user browsing and mutations", async ({ page }) => {
  const api = await mockDirectory(page, { status: { enabled: true, available: false, message: "コネクターへの接続に失敗しました。" } });
  await page.goto("/directory");
  await expect(page.getByRole("heading", { name: "Active Directory に接続できません" })).toBeVisible();
  expect(api.calls.some((path) => path.startsWith("/api/directory/users"))).toBe(false);
});

test("all metadata, common labels, readonly reasons and hidden current secrets are represented", async ({ page }) => {
  await mockDirectory(page);
  await selectAlice(page);
  await expect(page.getByText("表示名 (displayName)", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "属性 memberOf", exact: true })).toContainText("バックリンク");
  await expect(page.getByRole("region", { name: "属性 objectGUID", exact: true })).toContainText("システム属性");
  await expect(page.getByRole("region", { name: "属性 unicodePwd", exact: true })).toContainText("password 専用操作");
  await expect(page.getByRole("button", { name: "unicodePwd に値を追加", exact: true })).toHaveCount(0);
  expect(await page.content()).not.toContain("Never-display-current-password");
  expect(await page.content()).not.toContain("Never-display-private-value");
  await page.getByLabel("属性を検索（名前・日本語ラベル・構文）").fill("schemaExtension");
  await expect(page.getByRole("region", { name: "属性 schemaExtensionField", exact: true })).toBeVisible();
  await expect(page.getByText("1 / 13 属性を表示", { exact: false })).toBeVisible();
});

test("review sends exact int64, multiple values, clear arrays, base64 and descriptor flags", async ({ page }) => {
  const api = await mockDirectory(page);
  await selectAlice(page);
  await page.getByLabel("accountExpires 値 1", { exact: true }).fill("9223372036854775806");
  await page.getByLabel("proxyAddresses 値 2", { exact: true }).fill("smtp:new@example.test");
  await page.getByLabel("thumbnailPhoto 値 1 (Base64)", { exact: true }).fill("AAEC/w==");
  await page.getByLabel("nTSecurityDescriptor 値 1 (Base64)", { exact: true }).fill("BAUG");
  await page.getByRole("button", { name: "description をクリア", exact: true }).click();
  await page.getByRole("button", { name: "属性の変更内容を確認", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("全値をクリア ([])");
  await expect(page.getByRole("button", { name: "確認して変更を申請", exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(0);
  await page.getByRole("checkbox", { name: "対象・変更内容・クリアする値を確認しました" }).check();
  await page.getByRole("button", { name: "確認して変更を申請", exact: true }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  const body = api.writes[0].body;
  expect(body.operation_id).toMatch(/^[0-9a-f-]{14}4[0-9a-f-]{21}$/);
  expect(body.expected_version).toBe(initialVersion);
  expect(body.confirmed).toBe(true);
  expect("changes" in body && body.changes).toEqual([
    { name: "description", values: [] },
    { name: "accountExpires", values: ["9223372036854775806"] },
    { name: "proxyAddresses", values: ["SMTP:alice@example.test", "smtp:new@example.test"] },
    { name: "thumbnailPhoto", values: ["AAEC/w=="] },
    { name: "nTSecurityDescriptor", values: ["BAUG"], security_descriptor_flags: 4 },
  ]);
  expect(api.writes[0].path).toBe(`/api/directory/users/${firstId}/approvals`);
  expect(api.detailVersions[api.detailVersions.length - 1]).toBe(initialVersion);
  await expect(page.getByText("変更申請を保存しました。", { exact: false })).toBeVisible();
  const history = page.getByRole("region", { name: "操作履歴", exact: true });
  await expect(history).toContainText(actorId);
  await expect(history).not.toContainText("9223372036854775806");
  await expect(history).not.toContainText("Original description");
});

test("invalid base64 and integer constraints block review", async ({ page }) => {
  const api = await mockDirectory(page);
  await selectAlice(page);
  await page.getByLabel("thumbnailPhoto 値 1 (Base64)", { exact: true }).fill("not base64!");
  await expect(page.getByRole("button", { name: "属性の変更内容を確認", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "thumbnailPhoto の編集を戻す", exact: true }).click();
  await page.getByLabel("accountExpires 値 1", { exact: true }).fill("9223372036854775808");
  await expect(page.getByRole("button", { name: "属性の変更内容を確認", exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(0);
});

test("connector SID and boolean strings round-trip through the requested editor formats; UTC times remain unchanged", async ({ page }) => {
  const api = await mockDirectory(page);
  const sid = "S-1-5-32-544";
  const sidBase64 = "AQIAAAAAAAUgAAAAIAIAAA==";
  await page.route(`**/api/directory/users/${firstId}`, (route) => route.fulfill({ json: {
    ...user(), attributes: [
      attribute("testSid", { syntax: "sid", values: [sid], value_state: "present" }),
      attribute("testBoolean", { syntax: "boolean", values: ["false"], value_state: "present" }),
      attribute("testUtc", { syntax: "time", values: ["260917120000Z"], value_state: "present" }),
    ],
  } }));
  await selectAlice(page);
  await expect(page.getByLabel("testSid 値 1 (Base64)", { exact: true })).toHaveValue(sidBase64);
  await expect(page.getByLabel("testBoolean 値 1", { exact: true })).toHaveValue("FALSE");
  await page.getByLabel("testSid 値 1 (Base64)", { exact: true }).fill("AQIAAAAAAAUgAAAAIQIAAA==");
  await page.getByLabel("testBoolean 値 1", { exact: true }).fill("TRUE");
  await page.getByLabel("testUtc 値 1", { exact: true }).fill("260918120000Z");
  await confirmAttributes(page);
  await expect.poll(() => api.writes.length).toBe(1);
  expect("changes" in api.writes[0].body && api.writes[0].body.changes).toEqual([
    { name: "testSid", values: ["S-1-5-32-545"] },
    { name: "testBoolean", values: ["true"] },
    { name: "testUtc", values: ["260918120000Z"] },
  ]);
});

test("unsupported metadata is explicitly readonly and extension names do not collide with object properties", async ({ page }) => {
  await mockDirectory(page);
  await page.route(`**/api/directory/users/${firstId}`, (route) => route.fulfill({ json: {
    ...user(), attributes: [
      attribute("constructor", { values: ["Original"], value_state: "present" }),
      { ...attribute("futureAttribute"), syntax: "future_syntax" },
      attribute("descriptorWithoutFlags", { syntax: "security_descriptor" }),
    ],
  } }));
  await selectAlice(page);
  await expect(page.getByLabel("constructor 値 1", { exact: true })).toHaveValue("Original");
  await page.getByLabel("constructor 値 1", { exact: true }).fill("Updated");
  await expect(page.getByRole("region", { name: "属性 futureAttribute", exact: true })).toContainText("未対応の構文");
  await expect(page.getByRole("button", { name: "futureAttribute に値を追加", exact: true })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "属性 descriptorWithoutFlags", exact: true })).toContainText("フラグ");
  await expect(page.getByRole("button", { name: "属性の変更内容を確認", exact: true })).toBeEnabled();
});

test("LDAP OID descriptors and full custom SD replacements serialize while unsupported partial SD remains readonly", async ({ page }) => {
  const api = await mockDirectory(page);
  await page.route(`**/api/directory/users/${firstId}`, (route) => route.fulfill({ json: {
    ...user(), attributes: [
      attribute("testOid", { syntax: "oid", values: ["person"], value_state: "present" }),
      attribute("customFullSd", { syntax: "security_descriptor", values: ["AQID"], value_state: "present", security_descriptor_flags: 15 }),
      attribute("customPartialSd", { syntax: "security_descriptor", values: ["AQID"], value_state: "present", security_descriptor_flags: 4 }),
    ],
  } }));
  await selectAlice(page);
  await expect(page.getByRole("region", { name: "属性 customPartialSd", exact: true })).toContainText("部分更新に対応していません");
  await expect(page.getByLabel("customPartialSd 値 1 (Base64)", { exact: true })).toHaveCount(0);
  await page.getByLabel("testOid 値 1", { exact: true }).fill("user");
  await page.getByLabel("customFullSd 値 1 (Base64)", { exact: true }).fill("BAUG");
  await confirmAttributes(page);
  await expect.poll(() => api.writes.length).toBe(1);
  expect("changes" in api.writes[0].body && api.writes[0].body.changes).toEqual([
    { name: "testOid", values: ["user"] },
    { name: "customFullSd", values: ["BAUG"], security_descriptor_flags: 15 },
  ]);
});

test("assisted reset has no editable password and reports safe validation failures without automatic replay", async ({ page }) => {
  const api = await mockDirectory(page, { reject: 422 });
  await selectAlice(page);
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await expect(page.getByRole("dialog").locator("input[type=password]")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "確認してパスワードをリセット" })).toBeDisabled();
  expect(api.writes).toHaveLength(0);
  await page.getByRole("checkbox", { name: "本人・対象を確認し、AD パスワードのリセットに同意します" }).check();
  await page.getByRole("button", { name: "確認してパスワードをリセット" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("要求拒否");
  expect(api.writes).toHaveLength(1);
  expect(api.writes[0].path).toBe(`/api/directory/users/${firstId}/password`);
  expect(Object.keys(api.writes[0].body).sort()).toEqual(["confirmed", "expected_version", "operation_id"]);
  const storage = await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage }));
  expect(storage).not.toContain("Test-Password-123!");
  expect(page.url()).not.toContain("Test-Password");
  expect(await page.content()).not.toContain("Test-Password-123!");
  expect(await page.content()).not.toContain("DO-NOT-DISPLAY-INPUT");
  await page.getByRole("button", { name: "現在のレコードを再読み込み（編集を破棄）" }).click();
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await expect(page.getByRole("dialog").locator("input[type=password]")).toHaveCount(0);
});

for (const outcome of ["failed", "pending", "unknown"] as const) {
  test(`HTTP 200 ${outcome} never becomes optimistic success or an automatic write retry`, async ({ page }) => {
    const api = await mockDirectory(page, { outcome });
    await selectAlice(page);
    await reviewDescription(page);
    await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
    const notice = page.getByRole("region", { name: "このセッションの操作結果" });
    await expect(notice).toContainText(`Provider outcome: ${outcome}`);
    await expect(notice).not.toContainText("AD 側の成功応答を確認しました。");
    await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toBeDisabled();
    await page.waitForTimeout(250);
    expect(api.writes).toHaveLength(1);
    await notice.getByRole("button", { name: "この操作の状況を確認" }).click();
    await expect.poll(() => api.calls.filter((path) => path.endsWith(api.writes[0].body.operation_id)).length).toBe(1);
    expect(api.writes).toHaveLength(1);
  });
}

test("uncertain network write retains request ID and only looks up that operation", async ({ page }) => {
  const api = await mockDirectory(page, { abortWrite: true, operationMissing: true });
  await selectAlice(page);
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  const notice = page.getByRole("region", { name: "このセッションの操作結果" });
  await expect(notice).toContainText("未検出でも未実行とは限りません");
  expect(api.writes).toHaveLength(1);
  const id = api.writes[0].body.operation_id;
  await expect(notice).toContainText(id);
  expect(api.calls.filter((path) => path === `/api/directory/operations/${id}`)).toHaveLength(1);
  await notice.getByRole("button", { name: "この操作の状況を確認" }).click();
  await expect.poll(() => api.calls.filter((path) => path === `/api/directory/operations/${id}`).length).toBe(2);
  expect(api.writes).toHaveLength(1);
});

test("pending changes become successful only after explicit status acknowledgement and then reload the record", async ({ page }) => {
  const api = await mockDirectory(page, { outcome: "pending" });
  await selectAlice(page);
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  const notice = page.getByRole("region", { name: "このセッションの操作結果" });
  await expect(notice).toContainText("処理待ち");
  const detailCount = api.calls.filter((path) => path === `/api/directory/users/${firstId}`).length;
  api.setOutcome("succeeded");
  await notice.getByRole("button", { name: "この操作の状況を確認" }).click();
  await expect(notice).toContainText("AD 側の成功応答を確認しました。");
  await expect.poll(() => api.calls.filter((path) => path === `/api/directory/users/${firstId}`).length).toBeGreaterThan(detailCount);
  await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toBeEnabled();
  expect(api.writes).toHaveLength(1);
});

test("password success is acknowledged and accessible after record refresh", async ({ page }) => {
  const api = await mockDirectory(page);
  await selectAlice(page);
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await page.getByRole("checkbox", { name: "本人・対象を確認し、AD パスワードのリセットに同意します" }).check();
  await page.getByRole("button", { name: "確認してパスワードをリセット" }).click();
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("成功: パスワードリセット");
  await expect.poll(() => api.detailVersions[api.detailVersions.length - 1]).toBe(nextVersion);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(api.writes).toHaveLength(1);
  expect(await page.content()).not.toContain("Reset-Success-123!");
});

test("409 discards stale review and requires a record reload before another edit", async ({ page }) => {
  const api = await mockDirectory(page, { reject: 409 });
  await selectAlice(page);
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("DC またはバージョンの再確認");
  await expect(page.getByLabel("description 値 1", { exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "現在のレコードを再読み込み（編集を破棄）" }).click();
  await expect(page.getByLabel("description 値 1", { exact: true })).toHaveValue("Original description");
  await expect(page.getByRole("button", { name: "属性の変更内容を確認", exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(1);
});

test("DC failover discards old review and only an explicitly reviewed new proof can write to the backup", async ({ page }) => {
  const api = await mockDirectory(page, { reject: 409 });
  await selectAlice(page);
  await expect(page.getByRole("region", { name: "DC の接続状態" })).toContainText(primaryDc);
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(primaryDc);
  expect(await page.content()).not.toContain(initialVersion);
  await reviewDescription(page);
  api.switchDc();
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect(page.getByRole("region", { name: "DC の接続状態" })).toContainText(secondaryDc);
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("DC またはバージョンの再確認");
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(primaryDc);
  await expect(page.getByLabel("description 値 1", { exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(1);
  expect(api.writes[0].body.expected_version).toBe(initialVersion);
  api.setRejection(undefined);
  await page.getByRole("button", { name: "現在のレコードを再読み込み（編集を破棄）" }).click();
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(secondaryDc);
  await expect(page.getByLabel("description 値 1", { exact: true })).toHaveValue("Original description");
  await expect(page.getByRole("button", { name: "属性の変更内容を確認", exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(1);
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect.poll(() => api.writes.length).toBe(2);
  expect(api.writes[1].body.expected_version).toBe(secondaryVersion);
  expect(api.writes[1].body.operation_id).not.toBe(api.writes[0].body.operation_id);
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText(secondaryDc);
});

test("unknown password result keeps the original DC and blocks new writes even after failover and reload", async ({ page }) => {
  const api = await mockDirectory(page, { abortWrite: true, outcome: "unknown" });
  await selectAlice(page);
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await page.getByRole("checkbox", { name: "本人・対象を確認し、AD パスワードのリセットに同意します" }).check();
  await page.getByRole("button", { name: "確認してパスワードをリセット" }).click();
  const notice = page.getByRole("region", { name: "このセッションの操作結果" });
  await expect(notice).toContainText("Provider outcome: unknown");
  await expect(notice).toContainText(primaryDc);
  expect(api.writes).toHaveLength(1);
  const id = api.writes[0].body.operation_id;
  api.switchDc();
  await page.getByRole("button", { name: "接続状態を再確認", exact: true }).click();
  await expect(page.getByRole("region", { name: "DC の接続状態" })).toContainText(secondaryDc);
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(secondaryDc);
  await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toBeDisabled();
  await notice.getByRole("button", { name: "この操作の状況を確認" }).click();
  await expect.poll(() => api.calls.filter((path) => path === `/api/directory/operations/${id}`).length).toBe(2);
  await expect(notice).toContainText(primaryDc);
  expect(api.writes).toHaveLength(1);
  expect(await page.content()).not.toContain("Uncertain-Password-123!");
});

test("all DCs unavailable still allows independent journal browsing and exact outcome lookup", async ({ page }) => {
  const api = await mockDirectory(page, { outcome: "unknown" });
  await page.route("**/api/directory/status", (route) => route.fulfill({
    status: 503, json: { detail: "使用可能な DC を確認できません。更新は再送しないでください。" },
  }));
  await page.goto("/directory");
  await expect(page.getByRole("alert")).toContainText("使用可能な DC を確認できません");
  await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
  const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
  await expect(history).toContainText(historyId);
  await expect(history).toContainText(primaryDc);
  await expect(history).toContainText("結果不明");
  expect(api.queryCalls.some((query) => !query.includes("user_id="))).toBe(true);
  await history.getByRole("button", { name: "履歴の操作状況を確認" }).click();
  await expect.poll(() => api.calls.filter((path) => path === `/api/directory/operations/${historyId}`).length).toBe(1);
  await expect(history.getByRole("alert")).toHaveCount(0);
  expect(api.calls.some((path) => path.startsWith("/api/directory/users"))).toBe(false);
  expect(api.writes).toHaveLength(0);
});

test("loss of every DC after a mutation leaves accessible audit controls but disables the old editor", async ({ page }) => {
  const api = await mockDirectory(page, { outcome: "unknown" });
  await selectAlice(page);
  await reviewDescription(page);
  await page.route("**/api/directory/status", (route) => route.fulfill({
    status: 503, json: { detail: "使用可能な DC を確認できません。更新は再送しないでください。" },
  }));
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect(page.getByText("使用可能な DC を確認できません。更新は再送しないでください。", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(primaryDc);
  await expect(page.getByLabel("description 値 1", { exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "現在のレコードを再読み込み（編集を破棄）" })).toBeDisabled();
  await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
  const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
  await expect(history).toContainText("結果不明");
  await history.getByRole("button", { name: "履歴の操作状況を確認" }).click();
  await expect.poll(() => api.calls.filter((path) => path.endsWith(api.writes[0].body.operation_id)).length).toBe(1);
  await expect(history).toContainText(primaryDc);
  expect(api.writes).toHaveLength(1);
});

test("a definite not-submitted journal result requires fresh review and is never resent automatically", async ({ page }) => {
  const api = await mockDirectory(page, { outcome: "failed", operationCode: "write_not_submitted" });
  await selectAlice(page);
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("DC またはバージョンの再確認");
  await expect(page.getByLabel("description 値 1", { exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "現在のレコードを再読み込み（編集を破棄）" }).click();
  await expect(page.getByLabel("description 値 1", { exact: true })).toHaveValue("Original description");
  await expect(page.getByLabel("description 値 1", { exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "属性の変更内容を確認", exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(1);
});

test("a DC switch during paging starts a new search instead of reusing the failed continuation", async ({ page }) => {
  const api = await mockDirectory(page);
  await page.goto("/directory");
  const list = page.getByRole("region", { name: "ユーザー一覧", exact: true });
  await expect(list.getByRole("button", { name: /Alice Example alice/ })).toBeVisible();
  let continuations = 0;
  let restarts = 0;
  await page.route("**/api/directory/users?*", async (route) => {
    if (new URL(route.request().url()).searchParams.has("cursor")) {
      continuations++;
      api.switchDc();
      return route.fulfill({ status: 503, json: { detail: "DC 切替により検索を継続できません。最初から検索し直してください。" } });
    }
    restarts++;
    return route.fallback();
  });
  await list.getByRole("button", { name: "ユーザーの次のページ" }).click();
  await expect(page.getByRole("region", { name: "DC の接続状態" })).toContainText(secondaryDc);
  await expect(list.getByRole("button", { name: /Alice Example alice/ })).toBeVisible();
  await expect(list.getByRole("button", { name: "ユーザーの前のページ" })).toBeDisabled();
  expect(continuations).toBe(1);
  expect(restarts).toBe(1);
  expect(api.writes).toHaveLength(0);
});

test("version proofs stay opaque and all mutation types reject numeric, malformed and oversized versions", () => {
  const edits = [
    { action: "attributes" as const, changes: [{ name: "department", values: ["new"] }] },
    { action: "password" as const },
    { action: "rename" as const, new_name: "New Name" },
  ];
  const largestProof = `dv1.${"a".repeat(4048)}.${"A".repeat(43)}`;
  expect(largestProof.length).toBe(4096);
  for (const edit of edits) {
    expect(validateEdit(edit, initialVersion)).toBeNull();
    expect(validateEdit(edit, secondaryVersion)).toBeNull();
    expect(validateEdit(edit, largestProof)).toBeNull();
    for (const version of ["1", "9007199254740993", "", `${initialVersion}\n`, `${initialVersion}=`,
      initialVersion.replace("dv1.", "dv2."), initialVersion.slice(0, -1), `${largestProof}A`]) {
      expect(validateEdit(edit, version)).toContain("再読み込み");
    }
  }
});

test("rename and move are dedicated, reviewed requests with optional fields omitted", async ({ page }) => {
  const api = await mockDirectory(page);
  await selectAlice(page);
  await page.getByRole("button", { name: "名前変更・移動", exact: true }).click();
  await expect(page.getByRole("button", { name: "名前変更・移動の内容を確認", exact: true })).toBeDisabled();
  await page.getByLabel("移動先の親 DN（任意）", { exact: true }).fill("OU=New,DC=example,DC=test");
  await page.getByRole("button", { name: "名前変更・移動の内容を確認", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("新しい名前: 変更しない");
  expect(api.writes).toHaveLength(0);
  await page.getByRole("checkbox", { name: "対象と名前・移動先を確認しました" }).check();
  await page.getByRole("button", { name: "確認して名前変更・移動" }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  expect(api.writes[0].path).toBe(`/api/directory/users/${firstId}/rename`);
  expect(api.writes[0].body).toEqual({
    operation_id: api.writes[0].body.operation_id, expected_version: initialVersion,
    confirmed: true, new_parent_dn: "OU=New,DC=example,DC=test",
  });
  await expect.poll(() => api.detailVersions[api.detailVersions.length - 1]).toBe(nextVersion);
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("delayed detail cannot replace a newer selected user", async ({ page }) => {
  const api = await mockDirectory(page, { delayDetail: true });
  await page.goto("/directory");
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await expect.poll(() => api.calls.includes(`/api/directory/users/${firstId}`)).toBe(true);
  await page.getByRole("button", { name: /Bob Example bob/ }).click();
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText("bob@example.test");
  await api.releaseDetail();
  await expect(page.getByLabel("displayName 値 1", { exact: true })).toHaveValue("Bob Example");
});

test("newer searches win and opaque cursors page users and history", async ({ page }) => {
  const api = await mockDirectory(page);
  await page.goto("/directory");
  await page.getByLabel("ユーザー検索語（任意・100 文字以内）").fill("slow");
  await page.getByRole("button", { name: "ユーザーを検索", exact: true }).click();
  await expect.poll(() => api.queryCalls.some((query) => query.includes("q=slow"))).toBe(true);
  await page.getByLabel("ユーザー検索語（任意・100 文字以内）").fill("bob");
  await page.getByRole("button", { name: "ユーザーを検索", exact: true }).click();
  await page.getByRole("button", { name: /Bob Example bob/ }).click();
  await api.releaseSearch();
  await expect(page.getByRole("button", { name: /Alice Example alice/ })).toHaveCount(0);
  await page.getByRole("button", { name: "履歴の次のページ" }).click();
  await expect(page.getByRole("region", { name: "操作履歴" })).toContainText("操作履歴はありません。");
  expect(api.queryCalls.some((query) => query.includes("cursor=opaque-history-cursor") && query.includes(`user_id=${secondId}`))).toBe(true);
  await page.getByRole("button", { name: "ユーザーの次のページ" }).click();
  await expect.poll(() => api.queryCalls.some((query) => query.includes("limit=50") && query.includes("q=bob") &&
    query.includes("cursor=opaque-user-cursor"))).toBe(true);
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toHaveCount(0);
});

test("user paging navigates cached pages backward and forward without replaying consumed cursors", async ({ page }) => {
  await mockDirectory(page);
  const requests = await mockForwardOnlyPaging(page, "users");
  await page.goto("/directory");
  const list = page.getByRole("region", { name: "ユーザー一覧", exact: true });
  const showPage = async (number: number) => {
    await expect(list.getByRole("button", { name: new RegExp(`Paged user ${number} page-${number}`) })).toBeVisible();
  };
  await showPage(1);
  for (const number of [2, 3, 4]) {
    await list.getByRole("button", { name: "ユーザーの次のページ" }).click();
    await showPage(number);
  }
  const fetched = requests.length;
  for (const number of [3, 2, 1]) {
    await list.getByRole("button", { name: "ユーザーの前のページ" }).click();
    await showPage(number);
  }
  for (const number of [2, 3, 4]) {
    await list.getByRole("button", { name: "ユーザーの次のページ" }).click();
    await showPage(number);
  }
  expect(requests).toHaveLength(fetched);
  await list.getByRole("button", { name: "ユーザーの次のページ" }).click();
  await showPage(5);
  expect(requests.filter((request) => request.cursor).map((request) => request.cursor?.split("-")[2])).toEqual(["1", "2", "3", "4"]);
  await expect(list.getByRole("button", { name: "ユーザーの次のページ" })).toBeDisabled();
  await expect(list.getByRole("alert")).toHaveCount(0);
});

for (const failure of [
  { status: 409, message: "継続カーソルは消費済みです。検索を最初からやり直してください。" },
  { status: 410, message: "検索の有効期限が切れました。検索を最初からやり直してください。" },
]) {
  test(`user paging ${failure.status} permits a cursor-free restart rather than retrying an invalid continuation`, async ({ page }) => {
    await mockDirectory(page);
    const requests = await mockForwardOnlyPaging(page, "users", failure);
    await page.goto("/directory");
    const list = page.getByRole("region", { name: "ユーザー一覧", exact: true });
    await list.getByLabel("ユーザー検索語（任意・100 文字以内）").fill("alice");
    await list.getByRole("button", { name: "ユーザーを検索", exact: true }).click();
    await expect(list.getByRole("button", { name: /Paged user 1 page-1/ })).toBeVisible();
    await list.getByRole("button", { name: "ユーザーの次のページ" }).click();
    await expect(list.getByRole("alert")).toContainText(failure.message);
    const fetched = requests.length;
    await list.getByRole("button", { name: "ユーザーの前のページ" }).click();
    await expect(list.getByRole("button", { name: /Paged user 1 page-1/ })).toBeVisible();
    await expect(list.getByRole("button", { name: "ユーザーの次のページ" })).toBeDisabled();
    expect(requests).toHaveLength(fetched);
    await list.getByRole("button", { name: "検索を最初からやり直す", exact: true }).click();
    await expect(list.getByRole("button", { name: /Paged user 1 page-1/ })).toBeVisible();
    expect(requests[requests.length - 1]).toEqual({ cursor: null, q: "alice" });
    await expect(list.getByRole("alert")).toHaveCount(0);
    await expect(list.getByRole("button", { name: "ユーザーの次のページ" })).toBeEnabled();
  });
}

test("history paging also caches backward navigation and refreshes from the beginning", async ({ page }) => {
  await mockDirectory(page);
  const requests = await mockForwardOnlyPaging(page, "operations");
  await selectAlice(page);
  const history = page.getByRole("region", { name: "操作履歴", exact: true });
  const showPage = async (number: number) => {
    await expect(history.getByText(`ページ ${number}`, { exact: true })).toBeVisible();
    await expect(history.getByText("操作履歴はありません。")).toBeVisible();
  };
  await showPage(1);
  for (const number of [2, 3, 4]) {
    await history.getByRole("button", { name: "履歴の次のページ" }).click();
    await showPage(number);
  }
  const fetched = requests.length;
  for (const number of [3, 2, 1]) {
    await history.getByRole("button", { name: "履歴の前のページ" }).click();
    await showPage(number);
  }
  for (const number of [2, 3, 4]) {
    await history.getByRole("button", { name: "履歴の次のページ" }).click();
    await showPage(number);
  }
  expect(requests).toHaveLength(fetched);
  await history.getByRole("button", { name: "履歴を更新", exact: true }).click();
  await showPage(1);
  expect(requests[requests.length - 1].cursor).toBeNull();
  expect(requests.filter((request) => request.cursor).map((request) => request.cursor?.split("-")[2])).toEqual(["1", "2", "3"]);
});

test("an in-flight operation remains associated with its original target after selection changes", async ({ page }) => {
  const api = await mockDirectory(page, { delayWrite: true, outcome: "failed" });
  await selectAlice(page);
  await reviewDescription(page);
  await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: /Bob Example bob/ }).click();
  await expect(page.getByLabel("displayName 値 1", { exact: true })).toHaveValue("Bob Example");
  await api.releaseWrite();
  const notice = page.getByRole("region", { name: "このセッションの操作結果" });
  await expect(notice).toContainText(firstId);
  await expect(notice).toContainText("Provider outcome: failed");
  await expect(page.getByRole("region", { name: "選択したユーザー" })).toContainText(secondId);
  expect(api.writes).toHaveLength(1);
});

test("edits and password state are destroyed when leaving the selected target", async ({ page }) => {
  await mockDirectory(page);
  await selectAlice(page);
  await page.getByLabel("description 値 1", { exact: true }).fill("Unsaved private edit");
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await page.getByRole("checkbox", { name: "本人・対象を確認し、AD パスワードのリセットに同意します" }).check();
  await page.getByRole("button", { name: "キャンセル", exact: true }).click();
  await page.getByRole("button", { name: /Bob Example bob/ }).click();
  await expect(page.getByLabel("displayName 値 1", { exact: true })).toHaveValue("Bob Example");
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await expect(page.getByLabel("description 値 1", { exact: true })).toHaveValue("Original description");
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await expect(page.getByRole("checkbox", { name: "本人・対象を確認し、AD パスワードのリセットに同意します" })).not.toBeChecked();
});

test("schema validation covers constraints, syntax, lossless values and bounded request sizes", () => {
  expect(validateAttribute(attribute("extension"), ["one", "two"])).toContain("単一値");
  expect(validateAttribute(attribute("required", { required: true }), [])).toContain("必須");
  expect(validateAttribute(attribute("boolean", { syntax: "boolean" }), ["true"])).toContain("TRUE");
  expect(validateAttribute(attribute("boolean", { syntax: "boolean" }), ["FALSE"])).toBeNull();
  expect(validateAttribute(attribute("number", { syntax: "integer", range_lower: 3, range_upper: 5 }), ["2"])).toContain("下限");
  expect(validateAttribute(attribute("number", { syntax: "integer" }), ["2147483648"])).toContain("表現範囲");
  expect(validateAttribute(attribute("number", { syntax: "large_integer" }), ["-9223372036854775808"])).toBeNull();
  expect(validateAttribute(attribute("time", { syntax: "time" }), ["20260230120000.0Z"])).not.toBeNull();
  expect(validateAttribute(attribute("time", { syntax: "time" }), ["20260917120000.0+0900"])).toBeNull();
  expect(isDn("CN=Doe\\, Jane+UID=123,OU=People,DC=example,DC=test")).toBe(true);
  expect(isDn("not-a-dn")).toBe(false);
  expect(validateAttribute(attribute("compound", { syntax: "dn_binary" }), ["B:4:00FF:CN=Alice,DC=example,DC=test"])).toBeNull();
  expect(validateAttribute(attribute("compound", { syntax: "dn_binary" }), ["B:3:00F:CN=Alice,DC=example,DC=test"])).not.toBeNull();
  expect(validateAttribute(attribute("compound", { syntax: "dn_string" }), ["S:3:a:b:CN=Alice,DC=example,DC=test"])).toBeNull();
  expect(validateAttribute(attribute("oid", { syntax: "oid" }), ["1.2.840.113556"])).toBeNull();
  expect(validateAttribute(attribute("oid", { syntax: "oid" }), ["user"])).toBeNull();
  expect(validateAttribute(attribute("oid", { syntax: "oid" }), ["custom-Class1"])).toBeNull();
  for (const invalid of ["1.40.2", "3.1.2", "a b", "user;", "-user", "1user", "user_"]) {
    expect(validateAttribute(attribute("oid", { syntax: "oid" }), [invalid])).not.toBeNull();
  }
  expect(validateAttribute(attribute("sid", { syntax: "sid" }), ["AQIAAAAAAAUgAAAAIAIAAA=="])).toBeNull();
  expect(validateAttribute(attribute("sid", { syntax: "sid" }), ["AQID"])).not.toBeNull();
  expect(validateAttribute(attribute("sid", { syntax: "sid" }), ["S-1-5-32"])).not.toBeNull();
  expect(validateAttribute(attribute("binary", { syntax: "binary", range_upper: 2 }), ["AQID"])).toContain("上限");
  expect(attributeReadonlyReason(attribute("sd", { syntax: "security_descriptor" }))).toContain("フラグ");
  expect(attributeReadonlyReason(attribute("sd", { syntax: "security_descriptor", security_descriptor_flags: 16 }))).toContain("フラグ");
  expect(attributeChange(attribute("nTSecurityDescriptor", { syntax: "security_descriptor", security_descriptor_flags: 7 }), ["AQID"]))
    .toEqual({ name: "nTSecurityDescriptor", values: ["AQID"], security_descriptor_flags: 7 });
  expect(attributeReadonlyReason(attribute("nTSecurityDescriptor", { syntax: "security_descriptor", security_descriptor_flags: 4 }))).toBeNull();
  expect(attributeReadonlyReason(attribute("customSd", { syntax: "security_descriptor", security_descriptor_flags: 4 }))).toContain("部分更新");
  expect(attributeReadonlyReason(attribute("customSd", { syntax: "security_descriptor", security_descriptor_flags: 15 }))).toBeNull();
  expect(validateAttribute(attribute("many", { single_valued: false }), Array(5001).fill("v"))).toContain("5000");
  expect(validateAttribute(attribute("large"), ["x".repeat(1048577)])).toContain("1 MiB");
  expect(validateEdit({ action: "attributes", changes: Array.from({ length: 201 }, (_, index) => ({ name: `a${index}`, values: [] })) }, initialVersion)).toContain("200");
  expect(validateEdit({ action: "attributes", changes: [{ name: "a", values: [] }, { name: "A", values: [] }] }, initialVersion)).toContain("同じ属性");
  expect(validateEdit({ action: "attributes", changes: [{ name: "a", values: ["x".repeat(1048576), "x".repeat(1048576)] }] }, initialVersion)).toContain("2 MiB");
  expect(validateEdit({ action: "rename" }, initialVersion)).toContain("必要");
  expect(validateOwnPassword("old", "x".repeat(257), "x".repeat(257))).toContain("256");
});

test("SID conversions preserve every bit and UTC validation rejects invalid calendar dates", () => {
  expect(sidToBase64("S-1-5-32-544")).toBe("AQIAAAAAAAUgAAAAIAIAAA==");
  expect(base64ToSid("AQIAAAAAAAUgAAAAIAIAAA==")).toBe("S-1-5-32-544");
  const fullSid = `S-1-0xffffffffffff${"-4294967295".repeat(15)}`;
  expect(base64ToSid(sidToBase64(fullSid))).toBe(fullSid);
  expect(() => sidToBase64("S-1-281474976710656-1")).toThrow();
  expect(() => sidToBase64("S-1-5-4294967296")).toThrow();
  expect(() => base64ToSid("AQIAAAAAAAUgAAAAIAIAAA=A")).toThrow();
  expect(() => base64ToSid("AgIAAAAAAAUgAAAAIAIAAA==")).toThrow();
  expect(validateAttribute(attribute("utc", { syntax: "time" }), ["260917120000Z"])).toBeNull();
  expect(validateAttribute(attribute("utc", { syntax: "time" }), ["260230120000Z"])).not.toBeNull();
  expect(validateAttribute(attribute("utc", { syntax: "time" }), ["000229120000Z"])).toBeNull();
  expect(validateAttribute(attribute("utc", { syntax: "time" }), ["990229120000Z"])).not.toBeNull();
  const attributes = [
    attribute("sid", { syntax: "sid", values: ["S-1-5-32-544"] }),
    attribute("flag", { syntax: "boolean", values: ["true"] }),
    attribute("secret", { syntax: "sid", values: ["do-not-decode"], value_state: "write_only" }),
  ];
  const editor = directoryUserForEditor({ ...user(), attributes });
  expect(editor.attributes.map((item) => item.values)).toEqual([["AQIAAAAAAAUgAAAAIAIAAA=="], ["TRUE"], []]);
  const changes = editor.attributes.slice(0, 2).map((item) => attributeChange(item, item.values));
  expect(directoryEditForConnector(editor.attributes, { action: "attributes", changes })).toEqual({
    action: "attributes", changes: [{ name: "sid", values: ["S-1-5-32-544"] }, { name: "flag", values: ["true"] }],
  });
});

async function fillOwnPassword(page: Page, current = "Current-Only-Synthetic!", next = "  New-Only-Synthetic!  ") {
  await page.getByLabel("現在の AD パスワード", { exact: true }).fill(current);
  await page.getByLabel("新しい AD パスワード", { exact: true }).fill(next);
  await page.getByLabel("新しい AD パスワード（確認）", { exact: true }).fill(next);
  await page.getByRole("checkbox", { name: "自分の AD パスワードを変更することを確認しました" }).check();
}
async function assistedReset(page: Page) {
  await page.getByRole("button", { name: "AD パスワードをリセット", exact: true }).click();
  await page.getByRole("checkbox", { name: "本人・対象を確認し、AD パスワードのリセットに同意します" }).check();
  await page.getByRole("button", { name: "確認してパスワードをリセット", exact: true }).click();
}
interface ApprovalMockOptions {
  status?: ApprovalStatus; requestedBy?: string; reviewError?: number; stale?: boolean;
  tamperedPreview?: boolean; expiredReview?: boolean; abortApprove?: boolean; delayApprove?: boolean;
  approveStatus?: ApprovalStatus; approveError?: number; reviewReadError?: number; longSd?: string;
}
const approvalReviewToken = (review: number) => `actor-bound-opaque-review-token-number-${review}`;
async function mockApprovalWorkflow(page: Page, options: ApprovalMockOptions = {}) {
  const sdChanges = options.longSd ? [{ name: "nTSecurityDescriptor", values: [options.longSd], security_descriptor_flags: 4 }] : undefined;
  let record = { ...approval(historyId, sdChanges), status: options.status ?? "pending", requested_by: options.requestedBy ?? actorId };
  const previewUser = user();
  if (options.longSd) previewUser.attributes = previewUser.attributes.map((attribute) =>
    attribute.name === "nTSecurityDescriptor" ? { ...attribute, values: [options.longSd!] } : attribute);
  const calls: string[] = [];
  const bodies: { action: string; body: { review_token?: string; confirmed?: boolean; reason?: string } }[] = [];
  let reviews = 0;
  let reviewReadError = options.reviewReadError;
  let heldApprove: Route | undefined;
  const result = () => {
    const status = options.approveStatus ?? "succeeded";
    const operation: Operation = {
      operation_id: record.id, user_id: record.user.id, actor_id: actorId, action: "attributes",
      status: status === "processing" ? "pending" : status === "failed" ? "failed" : status === "unknown" ? "unknown" : "succeeded",
      attribute_names: record.changes.map((change) => change.name), started_at: record.requested_at,
      completed_at: null, code: null, message: "承認操作の結果", domain_controller: secondaryDc,
      approval_request_id: record.id, requester_id: record.requested_by, approver_id: actorId,
    };
    record = { ...record, status, approved_by: actorId, approved_by_name: "Directory Admin", operation };
    return record;
  };
  await page.route("**/api/directory/approvals**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    calls.push(`${request.method()} ${url.pathname}`);
    if (request.method() === "GET") {
      if (reviews && reviewReadError && !url.pathname.endsWith("/approvals")) return route.fulfill({
        status: reviewReadError, json: { detail: "申請状況を取得できません。" },
      });
      return route.fulfill({ json: url.pathname.endsWith("/approvals")
        ? { items: [record], next_cursor: null } : record });
    }
    const action = url.pathname.split("/").pop() || "";
    bodies.push({ action, body: request.postDataJSON() });
    if (action === "review") {
      reviews++;
      if (options.reviewError === 409) {
        record = { ...record, status: "stale", message: "スキーマまたは権限が変更されました。新しい申請が必要です。" };
        return route.fulfill({ status: 409, json: { detail: record.message } });
      }
      if (options.reviewError) return route.fulfill({ status: options.reviewError, json: { detail: "最新 DC に接続できません。履歴は参照できます。" } });
      if (options.stale) record = { ...record, status: "stale", message: "対象属性の基準が変わりました。新しい申請が必要です。" };
      const review: ApprovalReview = {
        request: record,
        preview: { user: { ...previewUser, domain_controller: secondaryDc, version: secondaryVersion },
          changes: options.tamperedPreview ? [{ name: "description", values: ["tampered"] }] : record.changes,
          baseline_hash: "a".repeat(64), requires_approval: true },
        can_approve: !options.stale, review_token: options.stale ? null : approvalReviewToken(reviews),
        review_expires_at: options.expiredReview ? "2000-01-01T00:00:00Z" : "2099-01-01T00:00:00Z",
      };
      return route.fulfill({ json: review });
    }
    if (action === "approve") {
      if (options.approveError) return route.fulfill({ status: options.approveError, json: { detail: "確認トークンの実行者または期限が一致しません。最新情報を再確認してください。" } });
      if (options.delayApprove) { result(); heldApprove = route; return; }
      if (options.abortApprove) { result(); return route.abort("connectionreset"); }
      return route.fulfill({ json: result() });
    }
    record = { ...record, status: action === "reject" ? "rejected" : "cancelled" };
    return route.fulfill({ json: record });
  });
  return {
    calls, bodies, setReviewReadError: (status: number | undefined) => { reviewReadError = status; },
    releaseApprove: async () => { if (heldApprove) await heldApprove.fulfill({ json: record }); },
  };
}
async function openApproval(page: Page) {
  await page.goto(`/directory/approvals?request=${historyId}`);
  await expect(page.getByRole("region", { name: "選択した変更申請" })).toContainText(firstId);
}
async function reviewApproval(page: Page) {
  await page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" }).click();
  await expect(page.getByRole("dialog", { name: "最新情報の確認・承認して実行" })).toBeVisible();
}

async function savedOnlyDirectoryGate(page: Page, options: { admin: boolean; operator: boolean; historyError?: number }) {
  const calls: string[] = [];
  const blocked: string[] = [];
  await page.route("**/api/directory/**", (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push(`${request.method()} ${path}`);
    if (request.method() === "GET") {
      if (path.endsWith("/access")) return route.fulfill({ json: {
        enabled: false, can_self_service: false, is_operator: options.operator, can_approve: options.admin,
      } });
      if (path.endsWith("/status")) return route.fallback();
      const approvalRead = /^\/api\/directory\/approvals(?:\/[\da-f-]{36})?$/.test(path);
      const operationRead = /^\/api\/directory\/operations(?:\/[\da-f-]{36})?$/.test(path);
      if (approvalRead || operationRead) {
        if (!(approvalRead ? options.admin || options.operator : options.operator)) {
          return route.fulfill({ status: 403, json: { detail: "履歴の参照権限がありません。" } });
        }
        if (options.historyError) return route.fulfill({
          status: options.historyError, json: { detail: "保存済み履歴の鍵またはデータベース設定を確認してください。" },
        });
        return route.fallback();
      }
    }
    blocked.push(`${request.method()} ${path}`);
    return route.fulfill({ status: 503, json: { detail: "変更処理と本人・ユーザー照会は停止中です。" } });
  });
  return { calls, blocked };
}

test("v2 operator without administrator role can manage users; admin alone only gets the approval queue", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false, operator: true });
  await selectAlice(page);
  await expect(page.getByRole("button", { name: "名前変更・移動", exact: true })).toBeEnabled();
  await expect(page.locator("nav").getByText("AD 変更申請・承認", { exact: true })).toBeVisible();
  expect(api.calls.some((path) => path === "/api/directory/users")).toBe(true);
  await page.unrouteAll();
  const admin = await mockDirectory(page, { admin: true, operator: false });
  await mockApprovalWorkflow(page);
  await page.goto("/directory");
  await expect(page.getByRole("heading", { name: "AD 変更申請・承認", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toHaveCount(0);
  expect(admin.calls.some((path) => /\/directory\/(users|operations|self)/.test(path))).toBe(false);
});

test("directory menus and pages follow MOUNTAIN user status: 0 is active, 1 suspended and 2 retired are not", async ({ page }) => {
  await mockDirectory(page, { admin: true, operator: true, userStatus: 0 });
  await page.goto("/account/password");
  const nav = page.locator("nav");
  await expect(page.getByRole("heading", { name: "自分の AD パスワードを変更" })).toBeVisible();
  for (const label of ["Active Directory", "AD 変更申請・承認", "自分の AD パスワード"])
    await expect(nav.getByText(label, { exact: true })).toBeVisible();
  for (const userStatus of [1, 2]) {
    await page.unrouteAll();
    await mockDirectory(page, { admin: true, operator: true, userStatus });
    for (const path of ["/directory", "/directory/approvals", "/account/password"]) {
      await page.goto(path);
      await expect(page.getByText("この画面を表示する権限がありません")).toBeVisible();
      for (const label of ["Active Directory", "AD 変更申請・承認", "自分の AD パスワード"])
        await expect(nav.getByText(label, { exact: true })).toHaveCount(0);
      await expect(page.getByRole("heading", { name: "自分の AD パスワードを変更" })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toHaveCount(0);
    }
  }
});

test("v2 ordinary active user changes own password with exact three fields and clears them before awaiting", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false, operator: false, delayWrite: true, outcome: "failed" });
  const consoleMessages: string[] = [];
  page.on("console", (message) => consoleMessages.push(message.text()));
  await page.goto("/account/password");
  await expect(page.locator("nav").getByText("自分の AD パスワード", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "本人の AD アカウント" })).toContainText(ownId);
  for (const label of ["現在の AD パスワード", "新しい AD パスワード", "新しい AD パスワード（確認）"]) {
    await expect(page.getByLabel(label, { exact: true })).toHaveAttribute("type", "password");
  }
  await fillOwnPassword(page);
  await page.getByLabel("新しい AD パスワード（確認）", { exact: true }).fill("New-Only-Synthetic!");
  await expect(page.getByRole("button", { name: "確認して自分のパスワードを変更" })).toBeDisabled();
  await expect(page.getByRole("alert")).toContainText("一致しません");
  expect(api.writes).toHaveLength(0);
  await page.getByLabel("新しい AD パスワード（確認）", { exact: true }).fill("  New-Only-Synthetic!  ");
  await page.getByRole("button", { name: "確認して自分のパスワードを変更" }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  for (const input of await page.locator("input[type=password]").all()) await expect(input).toHaveValue("");
  expect(api.writes[0].path).toBe("/api/directory/self/password");
  expect(api.writes[0].body).toMatchObject({
    current_password: "Current-Only-Synthetic!", new_password: "  New-Only-Synthetic!  ",
    new_password_confirmation: "  New-Only-Synthetic!  ", confirmed: true, expected_version: initialVersion,
  });
  expect(Object.keys(api.writes[0].body).sort()).toEqual([
    "confirmed", "current_password", "expected_version", "new_password", "new_password_confirmation", "operation_id",
  ]);
  const storage = await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage }));
  expect(storage + page.url() + consoleMessages.join("\n") + await page.content()).not.toContain("Only-Synthetic");
  await api.releaseWrite();
  await expect(page.getByRole("region", { name: `操作 ${api.writes[0].body.operation_id}` })).toContainText("失敗: 本人パスワード変更");
  expect(api.calls.some((path) => path === "/api/directory/users")).toBe(false);
});

test("v2 self password lost response and missing journal use only the own original operation endpoint", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false, abortWrite: true, operationMissing: true });
  await page.goto("/account/password");
  await fillOwnPassword(page);
  await page.getByRole("button", { name: "確認して自分のパスワードを変更" }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  const id = api.writes[0].body.operation_id;
  const notice = page.getByRole("region", { name: `操作 ${id}` });
  await expect(notice).toContainText("未検出でも未実行とは限りません");
  await notice.getByRole("button", { name: "この操作の状況を確認" }).click();
  await expect.poll(() => api.calls.filter((path) => path === `/api/directory/self/operations/${id}`).length).toBe(2);
  await page.getByRole("button", { name: "本人の現在情報を再読み込み" }).click();
  await expect(page.getByLabel("現在の AD パスワード", { exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(1);
  expect(api.calls.some((path) => path.startsWith("/api/directory/operations"))).toBe(false);
});

test("v2 own password success reloads the identity only after acknowledgement and navigation clears drafts", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false, outcome: "pending" });
  await page.goto("/account/password");
  await fillOwnPassword(page);
  await page.getByRole("button", { name: "確認して自分のパスワードを変更" }).click();
  await expect.poll(() => api.writes.length).toBe(1);
  const notice = page.getByRole("region", { name: `操作 ${api.writes[0].body.operation_id}` });
  await expect(notice).toContainText("処理待ち");
  const reads = api.calls.filter((path) => path === "/api/directory/self").length;
  api.setOutcome("succeeded");
  await notice.getByRole("button", { name: "この操作の状況を確認" }).click();
  await expect.poll(() => api.calls.filter((path) => path === "/api/directory/self").length).toBe(reads + 1);
  await expect(notice).toContainText("成功: 本人パスワード変更");
  await fillOwnPassword(page);
  await page.goto("/account/password");
  await expect(page.getByLabel("現在の AD パスワード", { exact: true })).toHaveValue("");
  expect(api.writes).toHaveLength(1);
});

for (const mode of ["disabled", "cloud", "unsupported", "dev"] as const) {
  test(`v2 self password ${mode} state is explicit without retries or an editable target`, async ({ page }) => {
    const api = await mockDirectory(page, { admin: false,
      ...(mode === "disabled" ? { status: { enabled: false, available: false, message: "無効" } } : {}),
      ...(mode === "cloud" ? { selfError: 409 } : {}),
      ...(mode === "unsupported" ? { selfService: false } : {}),
    });
    if (mode === "dev") await page.route("**/api/directory/access", (route) =>
      route.fulfill({ status: 503, json: { detail: "開発用認証では Directory API は利用できません。" } }));
    await page.goto("/account/password");
    await expect(page.getByText(mode === "cloud" ? /本人のオンプレミス SID を照合できません/ :
      mode === "dev" ? /開発用認証では Directory API は利用できません/ :
        mode === "disabled" ? /AD パスワード変更は無効/ : /自分の AD パスワード変更を利用できません/)).toBeVisible();
    await expect(page.locator("input[type=password]")).toHaveCount(0);
    expect(api.calls.filter((path) => path === "/api/directory/self")).toHaveLength(mode === "cloud" ? 1 : 0);
    expect(api.writes).toHaveLength(0);
  });
}

test("v2 own password validation errors redact submitted input and stale proof needs explicit reload", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false, reject: 422 });
  await page.goto("/account/password");
  await fillOwnPassword(page);
  await page.getByRole("button", { name: "確認して自分のパスワードを変更" }).click();
  await expect(page.getByText("入力内容を確認してください。", { exact: true })).toBeVisible();
  expect(await page.content()).not.toContain("DO-NOT-DISPLAY-INPUT");
  expect(await page.content()).not.toContain("Only-Synthetic");
  await page.getByRole("button", { name: "本人の現在情報を再読み込み" }).click();
  api.setRejection(409);
  await fillOwnPassword(page);
  await page.getByRole("button", { name: "確認して自分のパスワードを変更" }).click();
  await expect(page.getByText("DC またはバージョンの再確認が必要です。", { exact: false })).toBeVisible();
  await expect(page.getByLabel("現在の AD パスワード", { exact: true })).toBeDisabled();
  expect(api.writes).toHaveLength(2);
  expect(api.writes[0].body.operation_id).not.toBe(api.writes[1].body.operation_id);
});

test("v2 assisted self reset and reset without own identity binding are disabled", async ({ page }) => {
  await mockDirectory(page, { ownUserId: firstId });
  await selectAlice(page);
  await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toBeDisabled();
  await expect(page.getByRole("link", { name: "自分の AD パスワード変更へ" })).toBeVisible();
  await page.unrouteAll();
  await mockDirectory(page, { selfError: 409 });
  await selectAlice(page);
  await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toBeDisabled();
  await expect(page.getByText("本人 AD アカウントを照合できないため", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: "名前変更・移動", exact: true })).toBeEnabled();
});

for (const reveal of ["success", "lost", "expired", "wrong-actor"] as const) {
  test(`v2 generated reset reveal ${reveal} is deliberate, once only, and never causes another reset`, async ({ page }) => {
    const api = await mockDirectory(page);
    let reveals = 0;
    await page.route("**/api/directory/operations/*/password/reveal", async (route) => {
      reveals++;
      expect(route.request().postDataJSON()).toEqual({ confirmed: true });
      if (reveal === "lost") return route.abort("connectionreset");
      if (reveal !== "success") return route.fulfill({ status: reveal === "expired" ? 410 : 403, json: { detail: "表示できません。" } });
      return route.fulfill({ json: { operation_id: api.writes[0].body.operation_id, temporary_password: "Generated-Synthetic-Only!" } });
    });
    await selectAlice(page);
    await assistedReset(page);
    await expect(page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true })).toBeEnabled();
    expect(reveals).toBe(0);
    expect(Object.keys(api.writes[0].body).sort()).toEqual(["confirmed", "expected_version", "operation_id"]);
    await page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true }).click();
    await page.getByRole("checkbox", { name: "一回限りの表示と消去を理解しました" }).check();
    await page.getByRole("button", { name: "確認して一度だけ取得", exact: true }).click();
    if (reveal === "success") {
      await expect(page.getByLabel("一時 AD パスワード", { exact: true })).toHaveValue("Generated-Synthetic-Only!");
      const tracker = await page.evaluate(async () => {
        const path = "/src/api/directoryOperations.ts";
        const module = await import(path);
        return JSON.stringify(module.directoryOperationSnapshot());
      });
      expect(tracker).not.toContain("Generated-Synthetic");
    } else await expect(page.getByRole("dialog").getByRole("alert")).toContainText("再取得・自動再リセットは行いません");
    await page.getByRole("button", { name: "閉じて消去", exact: true }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true })).toBeDisabled();
    const storage = await page.evaluate(() => JSON.stringify({ local: localStorage, session: sessionStorage }));
    expect(storage + await page.content() + page.url()).not.toContain("Generated-Synthetic");
    await page.locator("nav").getByText("自分の AD パスワード", { exact: true }).click();
    await page.locator("nav").getByText("Active Directory", { exact: true }).click();
    await expect(page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true })).toBeDisabled();
    expect(reveals).toBe(1);
    expect(api.writes).toHaveLength(1);
  });
}

test("v2 failed or uncertain assisted reset cannot reveal or automatically retry", async ({ page }) => {
  const api = await mockDirectory(page, { outcome: "unknown" });
  await selectAlice(page);
  await assistedReset(page);
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("結果不明");
  await expect(page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true })).toHaveCount(0);
  expect(api.writes).toHaveLength(1);
});

test("v2 missing SD request creation response preserves ID and checks original request without direct attributes writes", async ({ page }) => {
  const api = await mockDirectory(page, { abortWrite: true });
  await selectAlice(page);
  await page.getByLabel("nTSecurityDescriptor 値 1 (Base64)", { exact: true }).fill("BAUG");
  await page.getByLabel("description 値 1", { exact: true }).fill("Mixed request");
  await confirmAttributes(page);
  await expect.poll(() => api.writes.length).toBe(1);
  const id = api.writes[0].body.operation_id;
  await expect(page.getByRole("region", { name: `変更申請 ${id}` })).toContainText("申請保存は AD 更新の成功を意味しません");
  expect(api.calls).toContain(`/api/directory/approvals/${id}`);
  expect(api.writes[0].path).toBe(`/api/directory/users/${firstId}/approvals`);
  expect(api.calls.some((path) => path === `/api/directory/users/${firstId}/attributes`)).toBe(false);
});

test("v2 admin without operator can self approve only the latest reviewed DC and immutable proposal", async ({ page }) => {
  const api = await mockDirectory(page, { admin: true, operator: false });
  const approvals = await mockApprovalWorkflow(page);
  await openApproval(page);
  await reviewApproval(page);
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("自己承認");
  await expect(dialog).toContainText(secondaryDc);
  await expect(dialog.getByRole("region", { name: "承認確認 nTSecurityDescriptor" })).toContainText("AQID");
  await expect(dialog).toContainText("BAUG");
  await expect(dialog).toContainText("security_descriptor_flags: 4");
  await expect(dialog.getByRole("button", { name: "承認して AD に実行" })).toBeDisabled();
  await dialog.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
  await dialog.getByRole("button", { name: "閉じる", exact: true }).click();
  await reviewApproval(page);
  await expect(page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" })).not.toBeChecked();
  await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
  await page.getByRole("button", { name: "承認して AD に実行" }).click();
  const detail = page.getByRole("region", { name: "選択した変更申請" });
  await expect(detail).toContainText("AD の成功応答を確認しました");
  await expect(detail).toContainText("承認者 UUID");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(approvals.bodies.filter((item) => item.action === "approve")).toEqual([
    { action: "approve", body: { review_token: approvalReviewToken(2), confirmed: true } },
  ]);
  expect(api.calls.some((path) => /\/directory\/(users|operations|self)/.test(path))).toBe(false);
});

test("v2 approval review valid beyond the browser timer limit stays open until its real expiry", async ({ page }) => {
  // The mocked review expires in 2099; at this fixed time an unclamped timeout wraps to a negative delay.
  await page.clock.setFixedTime(new Date("2026-10-01T00:00:00Z"));
  await mockDirectory(page, { admin: true, operator: false });
  const approvals = await mockApprovalWorkflow(page);
  await openApproval(page);
  await reviewApproval(page);
  await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
  await page.getByRole("button", { name: "承認して AD に実行" }).click();
  await expect(page.getByRole("region", { name: "選択した変更申請" })).toContainText("AD の成功応答を確認しました");
  await expect(page.getByText("最新確認の期限が切れました", { exact: false })).toHaveCount(0);
  expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(1);
});

test("v2 approval review keeps its title and approve controls on screen for large security descriptors", async ({ page }) => {
  // A real user descriptor is several kilobytes of Base64.
  const large = Buffer.from(Array.from({ length: 4000 }, (_, index) => index % 251)).toString("base64");
  await page.setViewportSize({ width: 1366, height: 768 });
  await mockDirectory(page, { admin: true, operator: false });
  await mockApprovalWorkflow(page, { longSd: large });
  await openApproval(page);
  await reviewApproval(page);
  const dialog = page.getByRole("dialog", { name: "最新情報の確認・承認して実行" });
  await expect(dialog.getByRole("region", { name: "承認確認 nTSecurityDescriptor" })).toContainText(large.slice(0, 32));
  await expect(dialog.getByText("最新情報の確認・承認して実行", { exact: true })).toBeInViewport();
  await expect(dialog.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" })).toBeInViewport();
  await expect(dialog.getByRole("button", { name: "承認して AD に実行" })).toBeInViewport();
});

for (const condition of ["stale", "tampered", "expired", "wrong-actor"] as const) {
  test(`v2 approval ${condition} fails closed and never silently rebases or replays`, async ({ page }) => {
    await mockDirectory(page, { operator: false });
    const approvals = await mockApprovalWorkflow(page, {
      stale: condition === "stale", tamperedPreview: condition === "tampered", expiredReview: condition === "expired",
      ...(condition === "wrong-actor" ? { approveError: 403 } : {}),
    });
    await openApproval(page);
    await page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" }).click();
    if (condition === "tampered") {
      await expect(page.getByRole("alert")).toContainText("保存済み申請が一致しません");
      await expect(page.getByRole("dialog")).toHaveCount(0);
    } else if (condition === "expired") {
      await expect(page.getByRole("alert")).toContainText("期限が切れました");
      await expect(page.getByRole("dialog")).toHaveCount(0);
    } else if (condition === "stale") {
      await expect(page.getByRole("button", { name: "承認して AD に実行" })).toBeDisabled();
      await page.getByRole("button", { name: "閉じる", exact: true }).click();
      await expect(page.getByText("古い基準への自動再適用は行いません。", { exact: false })).toBeVisible();
      await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toBeDisabled();
    } else {
      await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
      await page.getByRole("button", { name: "承認して AD に実行" }).click();
      await expect(page.getByRole("alert")).toContainText("実行者または期限が一致しません");
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await reviewApproval(page);
      await expect(page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" })).not.toBeChecked();
    }
    expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(condition === "wrong-actor" ? 1 : 0);
  });
}

for (const outcome of ["unknown", "processing", "failed"] as const) {
  test(`v2 approval ${outcome} uses original durable record and never becomes success or another execute`, async ({ page }) => {
    await mockDirectory(page, { operator: false });
    const approvals = await mockApprovalWorkflow(page, { abortApprove: outcome !== "failed", approveStatus: outcome });
    await openApproval(page);
    await reviewApproval(page);
    await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
    await page.getByRole("button", { name: "承認して AD に実行" }).click();
    const detail = page.getByRole("region", { name: "選択した変更申請" });
    await expect(detail).toContainText(outcome === "failed" ? "失敗" : "元の申請・操作 ID");
    await expect(detail).not.toContainText("AD の成功応答を確認しました");
    await page.getByRole("button", { name: "この申請の状況を確認" }).click();
    await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "自分の申請を取り消す" })).toBeDisabled();
    expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(1);
    expect(approvals.calls.filter((value) => value === `GET /api/directory/approvals/${historyId}`).length).toBeGreaterThanOrEqual(2);
  });
}

test("v2 operator authors can cancel pending requests but cannot approve; admins can reject with a reason", async ({ page }) => {
  await mockDirectory(page, { admin: false, operator: true });
  const own = await mockApprovalWorkflow(page);
  await openApproval(page);
  await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "この申請を却下" })).toHaveCount(0);
  await page.getByRole("button", { name: "自分の申請を取り消す" }).click();
  await page.getByRole("button", { name: "申請取消を確定" }).click();
  await expect(page.getByRole("region", { name: "選択した変更申請" })).toContainText("取消済み");
  expect(own.bodies).toEqual([{ action: "cancel", body: {} }]);
  await page.unrouteAll();
  await mockDirectory(page, { operator: false });
  const admin = await mockApprovalWorkflow(page, { requestedBy: secondId });
  await openApproval(page);
  await expect(page.getByRole("button", { name: "自分の申請を取り消す" })).toHaveCount(0);
  await page.getByRole("button", { name: "この申請を却下" }).click();
  await page.getByLabel("却下理由（任意・2000 文字以内）").fill("対象範囲を再確認してください");
  await page.getByRole("button", { name: "却下を確定" }).click();
  await expect(page.getByRole("region", { name: "選択した変更申請" })).toContainText("却下");
  expect(admin.bodies).toEqual([{ action: "reject", body: { reason: "対象範囲を再確認してください" } }]);
});

test("v2 durable approval history remains available during DC outage without operator-only API calls", async ({ page }) => {
  const api = await mockDirectory(page, { operator: false, statusError: 503 });
  const approvals = await mockApprovalWorkflow(page, { reviewError: 503 });
  await openApproval(page);
  await page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" }).click();
  await expect(page.getByRole("alert")).toContainText("最新 DC に接続できません");
  await expect(page.getByRole("region", { name: "選択した変更申請" })).toContainText("承認待ち");
  await page.getByRole("button", { name: "この申請の状況を確認" }).click();
  await expect(page.getByRole("region", { name: "選択した変更申請" })).toContainText(firstId);
  expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(0);
  expect(api.calls.some((path) => /\/directory\/(status|users|operations|self)/.test(path))).toBe(false);
});

test("v2 concurrent clicks and navigation never send a second approval while the original is in flight", async ({ page }) => {
  await mockDirectory(page, { operator: false });
  const approvals = await mockApprovalWorkflow(page, { delayApprove: true, approveStatus: "processing" });
  await openApproval(page);
  await reviewApproval(page);
  await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
  await page.getByRole("button", { name: "承認して AD に実行" }).click();
  await expect.poll(() => approvals.bodies.filter((item) => item.action === "approve").length).toBe(1);
  await expect(page.getByRole("button", { name: "この申請の状況を確認" })).toBeDisabled();
  await page.locator("nav").getByText("自分の AD パスワード", { exact: true }).click();
  await approvals.releaseApprove();
  await page.locator("nav").getByText("AD 変更申請・承認", { exact: true }).click();
  await page.getByRole("button", { name: `申請を開く ${historyId}` }).click();
  await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toBeDisabled();
  expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(1);
});

test("v2 exact non-ASCII password confirmation never normalizes and respects code-point bounds", () => {
  expect(validateOwnPassword("現在の値", "Pa\u0308ss", "Päss")).toContain("一致しません");
  expect(validateOwnPassword("現在の値", "  新しい値  ", "新しい値")).toContain("一致しません");
  expect(validateOwnPassword("現在の値", "😀".repeat(256), "😀".repeat(256))).toBeNull();
  expect(validateOwnPassword("現在の値", "😀".repeat(257), "😀".repeat(257))).toContain("256");
  expect(validateOwnPassword("", "新しい値", "新しい値")).toContain("現在");
});

test("v2 lost reset acknowledgement can reveal only after GET confirms original operation success", async ({ page }) => {
  const api = await mockDirectory(page, { abortWrite: true, outcome: "succeeded" });
  let reveals = 0;
  await page.route("**/api/directory/operations/*/password/reveal", (route) => {
    reveals++;
    return route.fulfill({ json: { operation_id: api.writes[0].body.operation_id, temporary_password: "Recovered-Synthetic!" } });
  });
  await selectAlice(page);
  await assistedReset(page);
  await expect(page.getByRole("region", { name: "このセッションの操作結果" })).toContainText("成功: パスワードリセット");
  expect(api.calls).toContain(`/api/directory/operations/${api.writes[0].body.operation_id}`);
  expect(reveals).toBe(0);
  await page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true }).click();
  await page.getByRole("checkbox", { name: "一回限りの表示と消去を理解しました" }).check();
  await page.getByRole("button", { name: "確認して一度だけ取得", exact: true }).click();
  await expect(page.getByLabel("一時 AD パスワード", { exact: true })).toHaveValue("Recovered-Synthetic!");
  expect(api.writes).toHaveLength(1);
  expect(reveals).toBe(1);
});

test("v2 late one-time secret response after closing is discarded and never redisplayed", async ({ page }) => {
  const api = await mockDirectory(page);
  let held: Route | undefined;
  let reveals = 0;
  await page.route("**/api/directory/operations/*/password/reveal", (route) => { reveals++; held = route; });
  await selectAlice(page);
  await assistedReset(page);
  await page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true }).click();
  await page.getByRole("checkbox", { name: "一回限りの表示と消去を理解しました" }).check();
  await page.getByRole("button", { name: "確認して一度だけ取得", exact: true }).click();
  await expect.poll(() => reveals).toBe(1);
  await page.getByRole("button", { name: "閉じて消去", exact: true }).click();
  if (!held) throw new Error("Expected delayed reveal request");
  await held.fulfill({ json: { operation_id: api.writes[0].body.operation_id, temporary_password: "Late-Secret-Synthetic!" } });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "一時パスワードを一度だけ表示", exact: true })).toBeDisabled();
  expect(await page.content()).not.toContain("Late-Secret");
  const tracker = await page.evaluate(async () => {
    const path = "/src/api/directoryOperations.ts";
    return JSON.stringify((await import(path)).directoryOperationSnapshot());
  });
  expect(tracker).not.toContain("Late-Secret");
  expect(api.writes).toHaveLength(1);
});

test("v2 durable successful reset history permits original operator reveal but not admin/other operator bypass", async ({ page }) => {
  await mockDirectory(page);
  let actor = actorId;
  let reveals = 0;
  await page.route("**/api/directory/operations?*", (route) => route.fulfill({ json: {
    items: [{
      operation_id: historyId, user_id: firstId, actor_id: actor, action: "password", status: "succeeded",
      attribute_names: ["unicodePwd", "pwdLastSet"], started_at: "2026-09-17T04:00:00Z",
      completed_at: "2026-09-17T04:00:01Z", code: null, message: "成功", domain_controller: primaryDc,
    }], next_cursor: null,
  } }));
  await page.route(`**/api/directory/operations/${historyId}/password/reveal`, (route) => {
    reveals++;
    return route.fulfill({ json: { operation_id: historyId, temporary_password: "History-Secret-Synthetic!" } });
  });
  await selectAlice(page);
  await page.getByRole("button", { name: "履歴の一時パスワード表示を確認" }).click();
  await expect(page.getByRole("dialog")).toContainText(historyId);
  await page.getByRole("button", { name: "閉じて消去" }).click();
  await page.getByRole("button", { name: "履歴の一時パスワード表示を確認" }).click();
  await page.getByRole("checkbox", { name: "一回限りの表示と消去を理解しました" }).check();
  await page.getByRole("button", { name: "確認して一度だけ取得" }).click();
  await expect(page.getByLabel("一時 AD パスワード")).toHaveValue("History-Secret-Synthetic!");
  await page.getByRole("button", { name: "閉じて消去" }).click();
  await expect(page.getByRole("region", { name: "操作履歴", exact: true })).not.toContainText("History-Secret");
  expect(reveals).toBe(1);
  actor = secondId;
  await page.goto("/directory");
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await expect(page.getByRole("region", { name: "操作履歴", exact: true })).toContainText(secondId);
  await expect(page.getByRole("button", { name: "履歴の一時パスワード表示を確認" })).toHaveCount(0);
  expect(reveals).toBe(1);
});

test("v2 approval GET terminal success resolves lost-response uncertainty without a second POST", async ({ page }) => {
  await mockDirectory(page, { operator: false });
  const approvals = await mockApprovalWorkflow(page, { abortApprove: true, approveStatus: "succeeded" });
  await openApproval(page);
  await reviewApproval(page);
  await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
  await page.getByRole("button", { name: "承認して AD に実行" }).click();
  const detail = page.getByRole("region", { name: "選択した変更申請" });
  await expect(detail).toContainText("AD の成功応答を確認しました");
  await expect(detail).not.toContainText("処理中または結果未確定です");
  expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(1);
});

test("v2 operators cannot display another author's approval even if an unexpected response is returned", async ({ page }) => {
  await mockDirectory(page, { admin: false, operator: true });
  await mockApprovalWorkflow(page, { requestedBy: secondId });
  await page.goto(`/directory/approvals?request=${historyId}`);
  await expect(page.getByRole("alert")).toContainText("この申請を表示する権限がありません");
  await expect(page.getByRole("button", { name: `申請を開く ${historyId}` })).toHaveCount(0);
  await expect(page.getByText("申請した変更内容（保存済み・編集不可）")).toHaveCount(0);
  expect(await page.content()).not.toContain("BAUG");
});

test("v2 changing the signed-in Entra actor discards the reviewed token and confirmation", async ({ page }) => {
  await mockDirectory(page, { auth: true, operator: false });
  const approvals = await mockApprovalWorkflow(page);
  await page.goto(`/directory/approvals?request=${historyId}`);
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await page.evaluate(async () => {
    const path = "/src/auth/msal.ts";
    const msal = (await import(path)).getMsal();
    const account = { homeAccountId: "original-approver", localAccountId: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
      tenantId: "11111111-1111-1111-1111-111111111111", environment: "login.windows.net", username: "original@example.test" };
    msal.getActiveAccount = () => account;
    msal.getAllAccounts = () => [account];
    msal.acquireTokenSilent = async () => ({ accessToken: "synthetic-actor-token" });
    await msal.handleRedirectPromise("#directory-original-approver");
  });
  await reviewApproval(page);
  await page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" }).check();
  await page.route("**/api/auth/me", (route) => route.fulfill({ json: {
    id: secondId, display_name: "Changed Approver", user_principal_name: "changed@example.test", mail: null,
    status: 0, is_admin: true, roles: [], permissions: ["screen.home"], cti_ext_num: null, cti_password: null,
  } }));
  const reloaded = page.waitForEvent("load");
  await page.evaluate(async () => {
    const path = "/src/auth/msal.ts";
    const msal = (await import(path)).getMsal();
    const account = { homeAccountId: "changed-approver", localAccountId: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      tenantId: "11111111-1111-1111-1111-111111111111", environment: "login.windows.net", username: "changed@example.test" };
    msal.getActiveAccount = () => account;
    msal.getAllAccounts = () => [account];
    void msal.handleRedirectPromise("#directory-changed-approver");
  });
  await reloaded;
  // Restore the synthetic MSAL account after the security-boundary document reload.
  await expect(page.getByRole("button", { name: "Microsoft 365 でサインイン" })).toBeVisible();
  await page.evaluate(async () => {
    const path = "/src/auth/msal.ts";
    const msal = (await import(path)).getMsal();
    const account = { homeAccountId: "changed-approver", localAccountId: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      tenantId: "11111111-1111-1111-1111-111111111111", environment: "login.windows.net", username: "changed@example.test" };
    msal.getActiveAccount = () => account;
    msal.getAllAccounts = () => [account];
    msal.acquireTokenSilent = async () => ({ accessToken: "synthetic-changed-token" });
    await msal.handleRedirectPromise("#directory-restored-synthetic-approver");
  });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByText("Changed Approver", { exact: false })).toBeVisible();
  await reviewApproval(page);
  await expect(page.getByRole("checkbox", { name: "最新の現在値・変更内容・DC を確認し、承認して実行します" })).not.toBeChecked();
  await expect(page.getByRole("dialog")).not.toContainText("自分が申請した変更を自己承認");
  expect(approvals.bodies.filter((item) => item.action === "approve")).toHaveLength(0);
});

test("v2 approval pagination reuses cached pages and recovers invalid cursors with a cursor-free restart", async ({ page }) => {
  await mockDirectory(page, { operator: false });
  const cursors: (string | null)[] = [];
  await page.route("**/api/directory/approvals?*", (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    cursors.push(cursor);
    if (cursor === "second") return route.fulfill({ status: 409, json: { detail: "検索を最初からやり直してください。" } });
    return route.fulfill({ json: { items: [approval()], next_cursor: cursor ? "second" : "first" } });
  });
  await page.goto("/directory/approvals");
  await page.getByRole("button", { name: "申請の次のページ" }).click();
  await expect(page.getByText("ページ 2", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "申請の前のページ" }).click();
  await page.getByRole("button", { name: "申請の次のページ" }).click();
  expect(cursors).toEqual([null, "first"]);
  await page.getByRole("button", { name: "申請の次のページ" }).click();
  await expect(page.getByRole("alert")).toContainText("一覧を最初から更新できます");
  await page.getByRole("button", { name: "申請一覧を最初から更新" }).click();
  await expect(page.getByText("ページ 1", { exact: true })).toBeVisible();
  expect(cursors).toEqual([null, "first", "second", null]);
});

for (const roles of [{ admin: true, operator: true }, { admin: false, operator: true }, { admin: true, operator: false }]) {
  test(`v2 saved-only disabled history permits authorized GETs and blocks every POST; admin ${roles.admin} operator ${roles.operator}`, async ({ page }) => {
    const api = await mockDirectory(page, { ...roles, outcome: "unknown" });
    const approvals = await mockApprovalWorkflow(page);
    const gate = await savedOnlyDirectoryGate(page, roles);
    await page.goto("/directory");
    await expect(page.locator("nav").getByText("Active Directory", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "ユーザーを検索", exact: true })).toHaveCount(0);
    if (roles.operator) {
      await expect(page.getByRole("heading", { name: "Active Directory の変更処理は停止中です" })).toBeVisible();
      await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
      const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
      await expect(history).toContainText(historyId);
      await expect(history).toContainText("バックエンドに保存済みの v2 履歴だけ");
      await expect(history).toContainText("Windows コネクターだけに保存された旧履歴は停止中に取得しません");
      await expect(history).toContainText("結果不明");
      await history.getByRole("button", { name: "履歴の操作状況を確認" }).click();
      await expect.poll(() => gate.calls.filter((call) => call === `GET /api/directory/operations/${historyId}`).length).toBe(1);
      await expect(history).toContainText("結果不明");
      await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "名前変更・移動", exact: true })).toHaveCount(0);
    }
    await openApproval(page);
    await expect(page.getByText("変更処理は停止中です。権限のある保存済み申請だけを表示します。最新の AD 情報は確認しません。", { exact: true })).toBeVisible();
    await expect(page.getByRole("region", { name: "変更申請一覧" })).toContainText(historyId);
    const detail = page.getByRole("region", { name: "選択した変更申請" });
    await expect(detail).toContainText("承認待ち");
    await detail.getByRole("button", { name: "この申請の状況を確認" }).click();
    await expect.poll(() => approvals.calls.filter((call) => call === `GET /api/directory/approvals/${historyId}`).length).toBe(2);
    if (roles.admin) {
      await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toBeDisabled();
      await expect(page.getByRole("button", { name: "この申請を却下" })).toBeDisabled();
    } else {
      await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "この申請を却下" })).toHaveCount(0);
    }
    await expect(page.getByRole("button", { name: "自分の申請を取り消す" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "承認して AD に実行" })).toHaveCount(0);
    if (!roles.operator) expect(gate.calls.some((call) => call.includes("/operations"))).toBe(false);
    expect(gate.blocked).toEqual([]);
    expect(gate.calls.every((call) => call.startsWith("GET "))).toBe(true);
    expect(approvals.bodies).toEqual([]);
    expect(api.writes).toHaveLength(0);
  });
}

test("v2 saved-only disabled history does not wait for connector status metadata", async ({ page }) => {
  const api = await mockDirectory(page, { admin: false, operator: true, outcome: "unknown" });
  let heldStatus: Route | undefined;
  await page.route("**/api/directory/status", (route) => { heldStatus = route; });
  const gate = await savedOnlyDirectoryGate(page, { admin: false, operator: true });
  await page.goto("/directory");
  await expect.poll(() => !!heldStatus).toBe(true);
  await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
  const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
  await expect(history).toContainText(historyId);
  await expect(history).toContainText("結果不明");
  await expect(history).toContainText("保存済みの v2 履歴だけ");
  if (!heldStatus) throw new Error("Expected a held status request");
  await heldStatus.fulfill({ json: { enabled: false, available: false, protocol_version: 1, message: "変更停止中" } });
  expect(gate.blocked).toEqual([]);
  expect(api.writes).toEqual([]);
});

test("v2 history mode changes discard source-specific cached pages and cursors", async ({ page }) => {
  const api = await mockDirectory(page);
  let enabled = true;
  const nativeFirst = "11111111-aaaa-4aaa-8aaa-111111111111";
  const nativeSecond = "22222222-aaaa-4aaa-8aaa-222222222222";
  const reads: { enabled: boolean; cursor: string | null }[] = [];
  const recorded = (id: string): Operation => ({
    operation_id: id, user_id: firstId, actor_id: actorId, action: "attributes", status: "unknown",
    attribute_names: ["description"], started_at: "2026-09-17T04:00:00Z", completed_at: null,
    code: null, message: "保存された未確定の結果", domain_controller: primaryDc,
  });
  await page.route("**/api/directory/status", (route) => route.fulfill({ json: {
    enabled, available: false, message: "履歴取得元の切り替え", protocol_version: enabled ? 2 : 1,
  } }));
  await page.route("**/api/directory/operations?*", (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    reads.push({ enabled, cursor });
    const next = enabled ? "native-next" : "database-next";
    if (cursor !== null && cursor !== next) {
      return route.fulfill({ status: 422, json: { detail: "別の取得元のカーソルは使用できません。" } });
    }
    const id = enabled ? cursor ? nativeSecond : nativeFirst : cursor ? ownId : historyId;
    return route.fulfill({ json: { items: [recorded(id)], next_cursor: cursor ? null : next } });
  });
  await page.goto("/directory");
  await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
  const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
  await expect(history).toContainText(nativeFirst);
  await history.getByRole("button", { name: "履歴の次のページ" }).click();
  await expect(history).toContainText(nativeSecond);
  enabled = false;
  await page.getByRole("button", { name: "接続状態を再確認" }).click();
  await expect(history).toContainText(historyId);
  await expect(history).not.toContainText(nativeSecond);
  await expect(history).toContainText("結果不明");
  await expect(history).toContainText("保存済みの v2 履歴だけ");
  await expect(history.getByRole("button", { name: "履歴の前のページ" })).toBeDisabled();
  await history.getByRole("button", { name: "履歴の次のページ" }).click();
  await expect(history).toContainText(ownId);
  enabled = true;
  await page.getByRole("button", { name: "接続状態を再確認" }).click();
  await expect(history).toContainText(nativeFirst);
  await expect(history).not.toContainText(ownId);
  await expect(history.getByRole("button", { name: "履歴の前のページ" })).toBeDisabled();
  expect(reads).toEqual([
    { enabled: true, cursor: null }, { enabled: true, cursor: "native-next" },
    { enabled: false, cursor: null }, { enabled: false, cursor: "database-next" },
    { enabled: true, cursor: null },
  ]);
  expect(api.writes).toEqual([]);
});

test("v2 saved-only disabled history survives status recheck without reopening password reveal", async ({ page }) => {
  const api = await mockDirectory(page);
  await page.route("**/api/directory/operations?*", (route) => route.fulfill({ json: {
    items: [{
      operation_id: historyId, user_id: firstId, actor_id: actorId, action: "password", status: "succeeded",
      attribute_names: ["unicodePwd", "pwdLastSet"], started_at: "2026-09-17T04:00:00Z",
      completed_at: "2026-09-17T04:00:01Z", code: null, message: "成功", domain_controller: primaryDc,
    }], next_cursor: null,
  } }));
  await page.goto("/directory");
  await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
  const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
  await expect(history).toContainText(historyId);
  const reveal = history.getByRole("button", { name: "履歴の一時パスワード表示を確認" });
  await expect(reveal).toBeEnabled();
  let enabled = false;
  let statusReads = 0;
  let delayedStatus: Route | undefined;
  const posts: string[] = [];
  const status = (): DirectoryStatus => ({ enabled, available: false, message: "テスト用構成変更", protocol_version: 2 });
  await page.route("**/api/directory/status", (route) => {
    if (++statusReads === 2) { delayedStatus = route; return; }
    return route.fulfill({ json: status() });
  });
  await page.route("**/api/directory/operations**", (route) => {
    if (route.request().method() === "GET") return route.fallback();
    posts.push(new URL(route.request().url()).pathname);
    return route.fulfill({ status: 503, json: { detail: "変更処理は停止中です。" } });
  });
  await page.getByRole("button", { name: "接続状態を再確認" }).click();
  await expect(history).toContainText("バックエンドに保存済みの v2 履歴だけ");
  await expect(history).toContainText(historyId);
  await expect(reveal).toBeDisabled();
  await page.getByRole("button", { name: "接続状態を再確認" }).click();
  await expect.poll(() => statusReads).toBe(2);
  await expect(reveal).toBeDisabled();
  if (!delayedStatus) throw new Error("Expected a held status request");
  await delayedStatus.fulfill({ json: status() });
  await expect(page.getByRole("button", { name: "接続状態を再確認" })).toBeEnabled();
  await history.getByRole("button", { name: "履歴を更新", exact: true }).click();
  await expect(history).toContainText(historyId);
  await expect(reveal).toBeDisabled();
  enabled = true;
  await page.getByRole("button", { name: "接続状態を再確認" }).click();
  await expect(reveal).toBeEnabled();
  expect(posts).toEqual([]);
  expect(api.writes).toHaveLength(0);
});

for (const scope of ["operator", "self"] as const) {
  test(`v2 saved-only disabled history respects ${scope} status scope and retains original IDs`, async ({ page }) => {
    const api = await mockDirectory(page, { outcome: "unknown" });
    if (scope === "self") {
      await page.goto("/account/password");
      await fillOwnPassword(page);
      await page.getByRole("button", { name: "確認して自分のパスワードを変更" }).click();
    } else {
      await selectAlice(page);
      await reviewDescription(page);
      await page.getByRole("button", { name: "確認して AD に保存", exact: true }).click();
    }
    await expect.poll(() => api.writes.length).toBe(1);
    const id = api.writes[0].body.operation_id;
    await expect(page.getByRole("region", { name: `操作 ${id}` })).toContainText("Provider outcome: unknown");
    const reads = api.calls.filter((path) => path.endsWith(`/operations/${id}`)).length;
    const gate = await savedOnlyDirectoryGate(page, { admin: true, operator: true });
    const destination = scope === "self" ? "自分の AD パスワード" : "Active Directory";
    const other = scope === "self" ? "Active Directory" : "自分の AD パスワード";
    await page.locator("nav").getByText(other, { exact: true }).click();
    await page.locator("nav").getByText(destination, { exact: true }).click();
    const notice = page.getByRole("region", { name: `操作 ${id}` });
    await expect(notice).toContainText("以前取得した結果");
    const lookup = notice.getByRole("button", { name: "この操作の状況を確認" });
    if (scope === "operator") {
      await expect(lookup).toBeEnabled();
      await lookup.click();
      await expect.poll(() => api.calls.filter((path) => path.endsWith(`/operations/${id}`)).length).toBe(reads + 1);
      await expect(notice).toContainText("結果不明");
      await expect(notice).toContainText("サーバーに保存済みの記録だけ");
    } else {
      await expect(lookup).toBeDisabled();
      expect(api.calls.filter((path) => path.endsWith(`/operations/${id}`))).toHaveLength(reads);
    }
    expect(gate.blocked).toEqual([]);
    expect(api.writes).toHaveLength(1);
  });
}

test("v2 saved-only disabled history still excludes ordinary users and live self service", async ({ page }) => {
  await mockDirectory(page, { admin: false, operator: false });
  const gate = await savedOnlyDirectoryGate(page, { admin: false, operator: false });
  await page.goto("/directory/approvals");
  await expect(page.getByText("この画面を表示する権限がありません")).toBeVisible();
  expect(gate.calls).toEqual([]);
  await page.goto("/account/password");
  await expect(page.getByText(/AD パスワード変更は無効/)).toBeVisible();
  await expect(page.getByLabel("現在の AD パスワード", { exact: true })).toHaveCount(0);
  expect(gate.calls).toEqual(["GET /api/directory/access"]);
  expect(gate.blocked).toEqual([]);
});

test("v2 saved-only disabled history preserves author filtering and rejects unexpected other-author detail", async ({ page }) => {
  await mockDirectory(page, { admin: false, operator: true });
  await mockApprovalWorkflow(page, { requestedBy: secondId });
  const gate = await savedOnlyDirectoryGate(page, { admin: false, operator: true });
  await page.goto(`/directory/approvals?request=${historyId}`);
  await expect(page.getByRole("region", { name: "変更申請一覧" })).toContainText("該当する申請はありません");
  const detail = page.getByRole("region", { name: "選択した変更申請" });
  await expect(detail.getByRole("alert")).toContainText("この申請を表示する権限がありません");
  await expect(detail).not.toContainText(firstId);
  await expect(detail.getByText("申請した変更内容（保存済み・編集不可）")).toHaveCount(0);
  expect(gate.blocked).toEqual([]);
});

test("v2 saved-only disabled history reports missing key or schema without fake records or automatic retry", async ({ page }) => {
  await mockDirectory(page);
  await mockApprovalWorkflow(page);
  const gate = await savedOnlyDirectoryGate(page, { admin: true, operator: true, historyError: 503 });
  await page.goto("/directory");
  await page.getByRole("button", { name: "DC 接続なしで操作履歴を確認" }).click();
  const history = page.getByRole("region", { name: "すべての操作履歴", exact: true });
  await expect(history.getByRole("alert")).toContainText("保存済み履歴の鍵またはデータベース設定");
  await expect(history).not.toContainText(historyId);
  await expect(history).not.toContainText("操作履歴はありません");
  await page.goto(`/directory/approvals?request=${historyId}`);
  await expect(page.getByRole("region", { name: "変更申請一覧" }).getByRole("alert")).toContainText("保存済み履歴の鍵またはデータベース設定");
  await expect(page.getByRole("region", { name: "選択した変更申請" }).getByRole("alert")).toContainText("保存済み履歴の鍵またはデータベース設定");
  expect(gate.calls.filter((call) => call.includes("/operations"))).toEqual(["GET /api/directory/operations"]);
  expect(gate.calls.filter((call) => call.includes("/approvals"))).toEqual([
    `GET /api/directory/approvals/${historyId}`, "GET /api/directory/approvals",
  ]);
  expect(gate.blocked).toEqual([]);
});

for (const readFails of [false, true]) {
  test(`v2 review 409 reconciles durable stale state without a preview or POST replay; read failure ${readFails}`, async ({ page }) => {
    const api = await mockDirectory(page, { operator: false });
    const approvals = await mockApprovalWorkflow(page, { reviewError: 409, reviewReadError: readFails ? 503 : undefined });
    await openApproval(page);
    await page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" }).click();
    const detail = page.getByRole("region", { name: "選択した変更申請" });
    await expect.poll(() => approvals.calls.filter((value) => value === `GET /api/directory/approvals/${historyId}`).length).toBe(2);
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "最新の DC 情報で承認内容を確認" })).toBeDisabled();
    if (readFails) {
      await expect(detail.getByRole("alert")).toContainText("申請状況を取得できません");
      await expect(detail).not.toContainText("実行済みの可能性があります");
      await expect(page.getByRole("button", { name: "自分の申請を取り消す" })).toBeDisabled();
      approvals.setReviewReadError(undefined);
      await page.getByRole("button", { name: "この申請の状況を確認" }).click();
      await expect.poll(() => approvals.calls.filter((value) => value === `GET /api/directory/approvals/${historyId}`).length).toBe(3);
    }

    await expect(detail).toContainText("基準変更・再申請が必要");
    await expect(detail).toContainText("古い基準への自動再適用は行いません");
    await expect(page.getByRole("button", { name: "この申請を却下" })).toBeDisabled();
    expect(approvals.bodies).toEqual([{ action: "review", body: {} }]);
    expect(api.calls.some((path) => /\/directory\/(users|operations|self)/.test(path))).toBe(false);
  });
}

test("cloud recovery waits for Entra completion, never uses the legacy reset, and reveals once", async ({ page }) => {
  const api = await mockCloudRecovery(page);
  await selectAlice(page);
  await expect(page.getByRole("button", { name: "AD パスワードをリセット", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Entra / AD パスワードをリセット", exact: true }).click();
  await expect(page.getByRole("button", { name: "確認してパスワードを再設定" })).toBeDisabled();
  await page.getByRole("checkbox", { name: "権限者として本人・対象・安全な受け渡し方法を確認しました" }).check();
  await page.getByRole("button", { name: "確認してパスワードを再設定" }).click();
  await expect(page.getByText("Entra の処理は保留中", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "生成値を一度だけ表示" })).toHaveCount(0);
  expect(api.starts).toHaveLength(1);
  expect(api.starts[0]).toMatchObject({ expected_version: initialVersion, confirmed: true, kind: "password" });
  api.finish();
  await page.getByRole("button", { name: "元の操作の結果を確認" }).click();
  await page.getByRole("checkbox", { name: "一回限りの表示を了承し、安全に本人へ受け渡します" }).check();
  await page.getByRole("button", { name: "生成値を一度だけ表示" }).click();
  await expect(page.getByLabel("一時パスワード", { exact: true })).toHaveValue("Fixture-Recovery+123");
  expect(api.reveals()).toBe(1);
  expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain("Fixture-Recovery+123");
  await page.getByRole("button", { name: /Bob Example bob/ }).click();
  await expect(page.getByLabel("一時パスワード", { exact: true })).toHaveCount(0);
});

test("cloud recovery can issue a TAP without writeback and never retries an uncertain reveal", async ({ page }) => {
  const api = await mockCloudRecovery(page, { passwordEnabled: false, abortReveal: true });
  await selectAlice(page);
  await expect(page.getByRole("button", { name: "Entra / AD パスワードをリセット", exact: true })).toBeDisabled();
  await confirmCloudRecovery(page, "tap");
  await page.getByRole("checkbox", { name: "一回限りの表示を了承し、安全に本人へ受け渡します" }).check();
  await page.getByRole("button", { name: "生成値を一度だけ表示" }).click();
  await expect(page.getByText("一回限りの表示を要求済みです。通信途絶でも再取得しません。")).toBeVisible();
  await expect(page.getByRole("button", { name: "生成値を一度だけ表示" })).toHaveCount(0);
  expect(api.reveals()).toBe(1);
  expect(api.starts[0].kind).toBe("tap");
  expect(api.starts).toHaveLength(1);
});

test("cloud recovery preserves the original operation after an uncertain send without automatic replay", async ({ page }) => {
  const api = await mockCloudRecovery(page, { abortStart: true });
  await selectAlice(page);
  await confirmCloudRecovery(page, "password");
  await expect(page.getByRole("button", { name: "元の操作の結果を確認" })).toBeEnabled();
  await page.getByRole("button", { name: "元の操作の結果を確認" }).click();
  await expect(page.getByText("変更結果が不明", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "生成値を一度だけ表示" })).toHaveCount(0);
  expect(api.starts).toHaveLength(1);
  await expect(page.getByText(`操作 ID: ${api.starts[0].operation_id}`, { exact: false })).toBeVisible();
});

test("cloud recovery resumes the original operation after navigation without another write", async ({ page }) => {
  const api = await mockCloudRecovery(page);
  await selectAlice(page);
  await confirmCloudRecovery(page, "password");
  await expect(page.getByText("Entra の処理は保留中", { exact: true })).toBeVisible();
  const id = api.starts[0].operation_id;
  await page.getByRole("button", { name: /Bob Example bob/ }).click();
  await page.getByRole("button", { name: /Alice Example alice/ }).click();
  await page.getByLabel("既存の操作 ID", { exact: true }).fill(id);
  await page.getByRole("button", { name: "再送せず既存の操作を確認" }).click();
  await expect(page.getByText("Entra の処理は保留中", { exact: true })).toBeVisible();
  expect(api.starts).toHaveLength(1);
});

test("cloud recovery clears a disclosed TAP at its display deadline", async ({ page }) => {
  await page.clock.install();
  const api = await mockCloudRecovery(page, { passwordEnabled: false });
  await selectAlice(page);
  await confirmCloudRecovery(page, "tap");
  await page.getByRole("checkbox", { name: "一回限りの表示を了承し、安全に本人へ受け渡します" }).check();
  await page.getByRole("button", { name: "生成値を一度だけ表示" }).click();
  await expect(page.getByLabel("Temporary Access Pass", { exact: true })).toHaveValue("Fixture-Recovery+123");
  await page.clock.fastForward(900001);
  await expect(page.getByLabel("Temporary Access Pass", { exact: true })).toHaveCount(0);
  expect(api.reveals()).toBe(1);
});
