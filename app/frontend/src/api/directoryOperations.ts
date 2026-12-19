import {
  DirectoryApiError, DirectoryEdit, Operation, UserSummary, directoryError,
  ChangeOwnPassword, OwnDirectoryUser, changeOwnDirectoryPassword, getOwnDirectoryOperation,
  getDirectoryOperation, resetDirectoryPassword, sendDirectoryEdit,
} from "./directory";

export interface TrackedOperation {
  id: string;
  user: UserSummary;
  action: Operation["action"];
  state: Operation["status"] | "submitting" | "rejected";
  operation?: Operation;
  message: string;
  stale: boolean;
  checking: boolean;
  ownerId: string;
  scope: "operator" | "self";
  revealAvailable?: boolean;
  revealExpiresAt?: string | null;
  revealAttempted?: boolean;
}

// Keep only operation identifiers/outcomes in memory across route changes, never request values.
let snapshot: TrackedOperation[] = [];
const revealClaims = new Set<string>();
const listeners = new Set<() => void>();
export const subscribeDirectoryOperations = (listener: () => void) => {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
};
export const directoryOperationSnapshot = () => snapshot;
function update(id: string, change: Partial<TrackedOperation>) {
  snapshot = snapshot.map((item) => item.id === id ? { ...item, ...change } : item);
  listeners.forEach((listener) => listener());
}
function acknowledge(tracked: TrackedOperation, operation: Operation) {
  if (operation.operation_id !== tracked.id || operation.user_id !== tracked.user.id ||
    operation.action !== tracked.action || operation.actor_id !== tracked.ownerId ||
    !["pending", "succeeded", "failed", "unknown"].includes(operation.status)) {
    throw new DirectoryApiError("操作の応答を照合できません。元の操作 ID で状況を確認してください。", 502);
  }
  update(tracked.id, {
    state: operation.status, operation: {
      operation_id: operation.operation_id, user_id: operation.user_id, actor_id: operation.actor_id,
      action: operation.action, status: operation.status, attribute_names: [...operation.attribute_names],
      started_at: operation.started_at, completed_at: operation.completed_at, code: operation.code,
      message: operation.message, domain_controller: operation.domain_controller,
      approval_request_id: operation.approval_request_id, requester_id: operation.requester_id, approver_id: operation.approver_id,
    }, message: operation.message,
    stale: operation.code === "stale_version" || operation.code === "write_not_submitted",
  });
}
export async function checkDirectoryOperation(id: string): Promise<void> {
  const tracked = snapshot.find((item) => item.id === id);
  if (!tracked || tracked.checking || tracked.state === "submitting") return;
  update(id, { checking: true });
  try {
    acknowledge(tracked, await (tracked.scope === "self" ? getOwnDirectoryOperation(id) : getDirectoryOperation(id)));
  } catch (error) {
    update(id, {
      message: `${directoryError(error)} 操作 ID を保持しています。未検出でも未実行とは限りません。再送信せず状況を確認してください。`,
    });
  } finally {
    update(id, { checking: false });
  }
}
export function hasUnresolvedOperation(userId: string): boolean {
  return snapshot.some((item) => item.user.id === userId &&
    ["submitting", "pending", "unknown"].includes(item.state));
}
export const passwordRevealClaimed = (id: string, actorId: string) => revealClaims.has(`${actorId}:${id}`);
export function claimPasswordReveal(id: string, actorId: string, historical?: TrackedOperation): boolean {
  const tracked = snapshot.find((item) => item.id === id) ?? historical;
  if (!tracked || tracked.ownerId !== actorId || tracked.action !== "password" || tracked.scope !== "operator" ||
    tracked.state !== "succeeded" || tracked.revealAttempted || passwordRevealClaimed(id, actorId) || tracked.revealAvailable === false ||
    tracked.operation?.operation_id !== id || tracked.operation.actor_id !== actorId || tracked.operation.user_id !== tracked.user.id ||
    tracked.operation.action !== "password" || tracked.operation.status !== "succeeded" ||
    (tracked.revealExpiresAt && Date.parse(tracked.revealExpiresAt) <= Date.now())) return false;
  revealClaims.add(`${actorId}:${id}`);
  update(id, { revealAttempted: true });
  return true;
}
export async function runDirectoryEdit(user: UserSummary, version: string, edit: DirectoryEdit, actorId: string): Promise<void> {
  if (hasUnresolvedOperation(user.id)) {
    throw new DirectoryApiError("この対象には結果未確定の操作があります。操作状況を確認してください。", 409);
  }
  const id = crypto.randomUUID();
  const tracked: TrackedOperation = {
    id, user: { id: user.id, dn: user.dn, account_name: user.account_name,
      display_name: user.display_name, user_principal_name: user.user_principal_name },
    action: edit.action, state: "submitting", message: "送信中です。", stale: false, checking: false,
    ownerId: actorId, scope: "operator",
  };
  snapshot = [tracked, ...snapshot];
  listeners.forEach((listener) => listener());
  try {
    const mutation = { operation_id: id, expected_version: version, confirmed: true as const };
    if (edit.action === "password") {
      const result = await resetDirectoryPassword(user.id, mutation);
      acknowledge(tracked, result.operation);
      update(id, { revealAvailable: result.operation.status === "succeeded" ? result.password_reveal_available : undefined,
        revealExpiresAt: result.reveal_expires_at });
    } else acknowledge(tracked, await sendDirectoryEdit(user.id, mutation, edit));
  } catch (error) {
    const rejected = error instanceof DirectoryApiError &&
      [400, 401, 403, 404, 409, 413, 422, 429].includes(error.status);
    update(id, {
      state: rejected ? "rejected" : "unknown", message: directoryError(error),
      stale: error instanceof DirectoryApiError && error.status === 409,
    });
    // A lost response is not permission to repeat a write. Read the original operation once.
    if (!rejected) await checkDirectoryOperation(id);
  }
}

export async function runOwnPasswordChange(user: OwnDirectoryUser, actorId: string,
  passwords: Pick<ChangeOwnPassword, "current_password" | "new_password" | "new_password_confirmation">): Promise<void> {
  if (hasUnresolvedOperation(user.id)) throw new DirectoryApiError("結果未確定の操作を先に確認してください。", 409);
  const id = crypto.randomUUID();
  const tracked: TrackedOperation = {
    id, user: { id: user.id, dn: user.dn, account_name: user.account_name,
      display_name: user.display_name, user_principal_name: user.user_principal_name },
    action: "password_change", state: "submitting", message: "自分のパスワード変更を送信中です。",
    stale: false, checking: false, ownerId: actorId, scope: "self",
  };
  snapshot = [tracked, ...snapshot];
  listeners.forEach((listener) => listener());
  try {
    acknowledge(tracked, await changeOwnDirectoryPassword({
      operation_id: id, expected_version: user.version, confirmed: true, ...passwords,
    }));
  } catch (error) {
    const rejected = error instanceof DirectoryApiError && [400, 401, 403, 404, 409, 413, 422, 429].includes(error.status);
    update(id, { state: rejected ? "rejected" : "unknown", message: directoryError(error),
      stale: error instanceof DirectoryApiError && error.status === 409 });
    if (!rejected) await checkDirectoryOperation(id);
  }
}
