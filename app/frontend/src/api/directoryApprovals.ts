import {
  ApprovalRequest, DirectoryApiError, DirectoryEdit, UserSummary, createDirectoryApproval,
  directoryError, getDirectoryApproval,
} from "./directory";

export interface ApprovalSubmission {
  id: string; actorId: string; userId: string; state: "submitting" | "recorded" | "uncertain" | "rejected"; message: string;
}
let snapshot: ApprovalSubmission[] = [];
const listeners = new Set<() => void>();
export const approvalSubmissionSnapshot = () => snapshot;
export const subscribeApprovalSubmissions = (listener: () => void) => {
  listeners.add(listener); return () => { listeners.delete(listener); };
};
function update(id: string, change: Partial<ApprovalSubmission>) {
  snapshot = snapshot.map((item) => item.id === id ? { ...item, ...change } : item);
  listeners.forEach((listener) => listener());
}
export const uncertainApprovalActions = new Set<string>();
export const hasUncertainApprovalSubmission = (userId: string, actorId: string) => snapshot.some((item) =>
  item.userId === userId && item.actorId === actorId && ["submitting", "uncertain"].includes(item.state));
export function acknowledgeApprovalSubmission(request: ApprovalRequest) {
  const item = snapshot.find((value) => value.id === request.id);
  if (item && item.userId === request.user.id && item.actorId === request.requested_by) {
    update(item.id, { state: "recorded", message: "元の申請を確認しました。申請保存は AD 更新の成功を意味しません。承認・操作状況を確認してください。" });
  }
}
export function definiteDirectoryRejection(error: unknown): boolean {
  return error instanceof DirectoryApiError && [400, 401, 403, 404, 409, 413, 422, 429].includes(error.status);
}
export function verifyApproval(request: ApprovalRequest, id: string): ApprovalRequest {
  if (request.id !== id) throw new DirectoryApiError("申請 ID の応答を照合できません。元の ID で状況を確認してください。", 502);
  return request;
}
export async function submitDirectoryApproval(user: UserSummary, version: string,
  edit: Extract<DirectoryEdit, { action: "attributes" }>, actorId: string): Promise<void> {
  const id = crypto.randomUUID();
  snapshot = [{ id, actorId, userId: user.id, state: "submitting", message: "変更申請を保存中です。AD 更新はまだ行いません。" }, ...snapshot];
  listeners.forEach((listener) => listener());
  const accept = (request: ApprovalRequest) => {
    verifyApproval(request, id);
    if (request.user.id !== user.id || request.requested_by !== actorId) throw new DirectoryApiError("申請の対象・申請者を照合できません。", 502);
    update(id, { state: "recorded", message: "変更申請を保存しました。申請画面で承認・実行状況を確認してください。申請保存は AD 更新の成功を意味しません。" });
  };
  try {
    accept(await createDirectoryApproval(user.id, {
      operation_id: id, expected_version: version, confirmed: true, changes: edit.changes,
      ...(edit.reason ? { reason: edit.reason } : {}),
    }));
  } catch (error) {
    update(id, { state: definiteDirectoryRejection(error) ? "rejected" : "uncertain", message: directoryError(error) });
    if (!definiteDirectoryRejection(error)) {
      try { accept(await getDirectoryApproval(id)); }
      catch (failure) { update(id, { message: `${directoryError(failure)} 元の申請 ID を保持しています。未検出も未実行の証明ではありません。再送信せず申請状況を確認してください。` }); }
    }
  }
}
