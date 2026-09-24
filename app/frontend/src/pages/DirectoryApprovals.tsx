import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  Badge, Button, Checkbox, Dialog, DialogActions, DialogBody, DialogContent, DialogSurface,
  DialogTitle, Field, MessageBar, MessageBarBody, Select, Spinner, Textarea,
} from "@fluentui/react-components";
import {
  ApprovalPage, ApprovalRequest, ApprovalReview, ApprovalStatus, AttributeChange, DirectoryAccess, DirectoryApiError,
  approveDirectoryApproval, cancelDirectoryApproval, directoryError, getDirectoryApproval, getDirectoryApprovals,
  rejectDirectoryApproval, reviewDirectoryApproval,
} from "../api/directory";
import { acknowledgeApprovalSubmission, definiteDirectoryRejection, uncertainApprovalActions, verifyApproval } from "../api/directoryApprovals";
import { useAuth } from "../auth/AuthContext";
import { DirectoryAccessGate } from "../components/directory/DirectoryAccess";
import { AuditRecord } from "../components/directory/DirectoryHistory";
import { useDirectoryStyles } from "../components/directory/DirectoryStyles";

const approvalLabels: Record<ApprovalStatus, string> = {
  pending: "承認待ち", processing: "処理中", succeeded: "成功", failed: "失敗", unknown: "結果不明",
  rejected: "却下", cancelled: "取消済み", stale: "基準変更・再申請が必要", expired: "期限切れ",
};
const approvalStatuses: ApprovalStatus[] = ["pending", "processing", "succeeded", "failed", "unknown", "rejected", "cancelled", "stale", "expired"];
const timestamp = (value: string | null) => value ? new Date(value).toLocaleString("ja-JP") : "—";
const MAX_TIMER_DELAY_MS = 2_147_483_647;
function sameChanges(left: AttributeChange[], right: AttributeChange[]): boolean {
  const canonical = (changes: AttributeChange[]) => JSON.stringify(changes.map((change) => ({
    name: change.name.toLowerCase(), values: change.values, flags: change.security_descriptor_flags ?? null,
  })).sort((a, b) => a.name.localeCompare(b.name)));
  return canonical(left) === canonical(right);
}

export default function DirectoryApprovals() {
  return <DirectoryAccessGate>{(access) => access.is_operator || access.can_approve
    ? <DirectoryApprovalsContent access={access} /> : <p role="alert">この画面を表示する権限がありません</p>}</DirectoryAccessGate>;
}

export function DirectoryApprovalsContent({ access }: { access: DirectoryAccess }) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const [searchParams] = useSearchParams();
  const initial = searchParams.get("request");
  const [selected, setSelected] = useState<string | null>(initial && /^[\da-f-]{36}$/i.test(initial) ? initial : null);
  const [filter, setFilter] = useState<ApprovalStatus | undefined>();
  const [cursor, setCursor] = useState<string | null>(null);
  const [pages, setPages] = useState<ApprovalPage[]>([]);
  const [index, setIndex] = useState(0);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [restart, setRestart] = useState(false);
  const page = pages[index];
  const cachedNext = index + 1 < pages.length;
  const refresh = () => { setCursor(null); setPages([]); setIndex(0); setLoading(true); setRestart(false); setRevision((value) => value + 1); };
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError("");
    getDirectoryApprovals(filter, undefined, cursor, controller.signal).then((result) => {
      if (!controller.signal.aborted) setPages((current) => [...current, { ...result,
        items: result.items.filter((item) => access.can_approve || item.requested_by === me?.id) }]);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) { setError(directoryError(failure)); setRestart(true); }
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [filter, cursor, revision, me?.id, access.can_approve]);
  return <div className={s.root}>
    <h1 className={s.heading}>AD 変更申請・承認</h1>
    <p>{access.can_approve ? "MOUNTAIN 管理者の申請キュー。オペレーターロールがなくても申請を参照できます。" : "自分が作成した変更申請を表示します。"}
      保存済み履歴の参照に AD 接続は不要です。最新確認・承認実行には機能の有効化と AD 接続が必要です。</p>
    <p>セキュリティ記述子と同時に編集した属性は一式で審査します。自己承認は許可されています。二者承認を保証する仕組みではありません。</p>
    {!access.enabled && <MessageBar intent="warning"><MessageBarBody>
      <p>変更処理は停止中です。権限のある保存済み申請だけを表示します。最新の AD 情報は確認しません。</p>
      <p>最新確認・承認・却下・取消を含むすべての変更処理は無効です。履歴の取得にはサーバー側の鍵とデータベース設定が必要です。</p>
    </MessageBarBody></MessageBar>}
    {access.is_operator && <Link to="/directory">AD ユーザー管理へ</Link>}
    <section className={s.card} aria-label="変更申請一覧">
      <Field label="申請状態で絞り込み"><Select value={filter ?? ""} disabled={loading} onChange={(_, data) => {
        const status = approvalStatuses.find((value) => value === data.value);
        setFilter(status); refresh();
      }}>
        <option value="">すべての状態</option>
        {approvalStatuses.map((value) => <option key={value} value={value}>{approvalLabels[value]}</option>)}
      </Select></Field>
      <Button disabled={loading} onClick={refresh}>申請一覧を最初から更新</Button>
      {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error} 一覧を最初から更新できます。</MessageBarBody></MessageBar>}
      {loading && <Spinner label="申請履歴を読み込み中…" />}
      {!loading && page?.items.length === 0 && <p>該当する申請はありません。</p>}
      {page?.items.map((request) => <article key={request.id} className={s.card}>
        <Badge>{approvalLabels[request.status]}</Badge>
        <p>{request.user.display_name} / {request.user.account_name}</p>
        <p>申請 ID: {request.id}</p><p>申請者: {request.requested_by_name} / {request.requested_by}</p>
        <p>{timestamp(request.requested_at)} / 属性: {request.changes.map((change) => change.name).join(", ")}</p>
        <Button onClick={() => setSelected(request.id)}>申請を開く {request.id}</Button>
      </article>)}
      <div className={s.row}>
        <Button disabled={loading || index === 0} onClick={() => setIndex((value) => value - 1)}>申請の前のページ</Button>
        <span>ページ {index + 1}</span>
        <Button disabled={loading || (!cachedNext && (!page?.next_cursor || restart))} onClick={() => {
          if (cachedNext) setIndex((value) => value + 1);
          else if (page?.next_cursor && !restart) { setLoading(true); setCursor(page.next_cursor); setIndex((value) => value + 1); }
        }}>申請の次のページ</Button>
      </div>
    </section>
    {selected && <ApprovalDetail requestId={selected} access={access} listRevision={revision} onChanged={refresh} />}
  </div>;
}

function ApprovalDetail({ requestId, access, listRevision, onChanged }: {
  requestId: string; access: DirectoryAccess; listRevision: number; onChanged: () => void;
}) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const [request, setRequest] = useState<ApprovalRequest | null>(null);
  const [review, setReview] = useState<ApprovalReview | null>(null);
  const [reviewActor, setReviewActor] = useState<string | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [decision, setDecision] = useState<"reject" | "cancel" | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [uncertain, setUncertain] = useState(uncertainApprovalActions.has(requestId));
  const [needsCurrentRequest, setNeedsCurrentRequest] = useState(false);
  const generation = useRef(0);
  const sending = useRef(false);
  const invalidateReview = () => { setReview(null); setReviewActor(null); setReviewOpen(false); setConfirmed(false); };
  const accept = (result: ApprovalRequest) => {
    if (!access.can_approve && result.requested_by !== me?.id) throw new DirectoryApiError("この申請を表示する権限がありません。", 403);
    if (!["pending", "processing", "unknown"].includes(result.status)) {
      uncertainApprovalActions.delete(result.id); setUncertain(false); setError("");
    }
    acknowledgeApprovalSubmission(result);
    setNeedsCurrentRequest(false);
    setRequest(result);
  };
  useEffect(() => {
    const active = ++generation.current;
    const controller = new AbortController();
    invalidateReview(); setDecision(null); setReason(""); setError(""); setRequest(null); setLoading(true);
    setUncertain(uncertainApprovalActions.has(requestId));
    getDirectoryApproval(requestId, controller.signal).then((result) => {
      verifyApproval(result, requestId);
      if (!controller.signal.aborted) accept(result);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(`${directoryError(failure)} 元の申請 ID: ${requestId}。未検出も未実行の証明ではありません。`);
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => { controller.abort(); if (generation.current === active) generation.current++; };
  }, [requestId, revision, listRevision, me?.id, access.can_approve]);
  useEffect(() => {
    if (!review?.review_expires_at) return;
    const expiry = Date.parse(review.review_expires_at);
    const expire = () => {
      invalidateReview(); setError("最新確認の期限が切れました。新しい DC 情報で再確認してください。");
    };
    let timer: ReturnType<typeof setTimeout>;
    // Browsers wrap delays above 2^31-1 ms to a signed 32-bit value, which can fire immediately.
    const arm = () => {
      const remaining = Number.isFinite(expiry) ? expiry - Date.now() : 0;
      timer = remaining > MAX_TIMER_DELAY_MS ? setTimeout(arm, MAX_TIMER_DELAY_MS) : setTimeout(expire, Math.max(0, remaining));
    };
    arm();
    return () => clearTimeout(timer);
  }, [review]);
  const pending = request?.id === requestId && request.status === "pending" && Date.parse(request.expires_at) > Date.now();
  const waiting = uncertain || request?.status === "processing" || request?.status === "unknown";
  const disabled = !access.enabled || loading || busy || needsCurrentRequest || !pending || waiting;
  const canApprove = !disabled && access.enabled && access.can_approve && review?.can_approve &&
    review.request.id === requestId && reviewActor === me?.id && !!review.review_token && !!review.preview?.requires_approval &&
    !!review.review_expires_at && Date.parse(review.review_expires_at) > Date.now();

  const act = async (action: "approve" | "reject" | "cancel") => {
    if (!request || !me || disabled || sending.current ||
      (action === "approve" && (!canApprove || !confirmed)) ||
      (action === "reject" && !access.can_approve) ||
      (action === "cancel" && request.requested_by !== me.id)) return;
    const token = review?.review_token;
    const active = generation.current;
    const id = request.id;
    const rejectionReason = reason;
    sending.current = true; setBusy(true); setError("");
    invalidateReview(); setDecision(null); setReason("");
    uncertainApprovalActions.add(id); setUncertain(true);
    try {
      const submit = () => {
        if (action === "approve") {
          if (!token) throw new DirectoryApiError("最新確認が無効です。新しい DC 情報で再確認してください。", 409);
          return approveDirectoryApproval(id, token);
        }
        return action === "reject" ? rejectDirectoryApproval(id, rejectionReason) : cancelDirectoryApproval(id);
      };
      const result = verifyApproval(await submit(), id);
      if (active === generation.current) accept(result);
      if (!["pending", "processing", "unknown"].includes(result.status)) {
        uncertainApprovalActions.delete(id);
        if (active === generation.current) setUncertain(false);
      }
      if (active === generation.current) onChanged();
    } catch (failure) {
      const definite = definiteDirectoryRejection(failure);
      if (definite) uncertainApprovalActions.delete(id);
      if (active === generation.current) {
        setUncertain(!definite);
        setError(`${directoryError(failure)} ${definite ? "再送信しません。申請状況と最新情報を確認してください。" : "実行済みの可能性があります。再送信・取消せず、元の申請状況だけを確認してください。"}`);
      }
      try {
        const result = verifyApproval(await getDirectoryApproval(id), id);
        if (active === generation.current) accept(result);
      } catch {
        if (active === generation.current) setError((message) => `${message} 状況も取得できませんでした。未検出でも未実行とは限りません。元の ID を保持しています。`);
      }
    } finally {
      sending.current = false;
      setBusy(false);
    }
  };

  return <section className={s.card} aria-label="選択した変更申請">
    <h2 className={s.heading}>変更申請の詳細</h2>
    <p>申請 ID: {requestId}</p>
    <Button disabled={loading || busy} onClick={() => { invalidateReview(); setRevision((value) => value + 1); }}>この申請の状況を確認</Button>
    {loading && <Spinner label="申請を読み込み中…" />}
    {error && <MessageBar role="alert" intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
    {needsCurrentRequest && <p>申請状況を再取得するまで操作できません。「この申請の状況を確認」で元の申請 ID を確認してください。</p>}
    {request && <>
      <Badge>{approvalLabels[request.status]}</Badge>
      <p>{request.message}</p>
      <p>対象: {request.user.display_name} / {request.user.account_name} / {request.user.user_principal_name || "UPN 未設定"}</p>
      <p className={s.value}>DN: {request.user.dn} / GUID: {request.user.id}</p>
      <p>申請時 DC: {request.domain_controller || "未報告"}</p>
      <p>申請者: {request.requested_by_name} / {request.requested_by}</p>
      <p>承認者: {request.approved_by_name || "—"} / {request.approved_by || "—"}</p>
      <p>申請: {timestamp(request.requested_at)} / 期限: {timestamp(request.expires_at)}</p>
      <p>承認: {timestamp(request.approved_at)} / 完了: {timestamp(request.completed_at)}</p>
      <p className={s.value}>申請理由: {request.reason || "なし"}</p>
      {request.requested_by === me?.id && <p>自分の申請です。管理者の場合は自己承認が許可されています。</p>}
      <details><summary>申請した変更内容（保存済み・編集不可）</summary>
        {request.changes.map((change) => <ProposedChange key={change.name} change={change} />)}
      </details>
      {waiting && <MessageBar intent="warning"><MessageBarBody>処理中または結果未確定です。実行済みの可能性があります。
        元の申請・操作 ID の状況を確認してください。承認の再送信・別 DC での再実行・取消は行いません。</MessageBarBody></MessageBar>}
      {(request.status === "stale" || request.status === "expired") && <p>この申請は実行できません。現在の対象を読み込み、新しい変更申請を作成してください。古い基準への自動再適用は行いません。</p>}
      {request.status === "succeeded" && <MessageBar intent="success"><MessageBarBody>
        {access.enabled ? "AD の成功応答を確認しました。" : "保存済みの実行結果は成功です。現在の AD 状態を再確認した結果ではありません。"}
        DC 間複製や Entra ID 同期の完了は保証しません。</MessageBarBody></MessageBar>}
      {request.operation && <AuditRecord operation={request.operation} />}
      <div className={s.row}>
        {access.can_approve && <Button disabled={disabled || !access.enabled} onClick={() => {
          if (disabled || sending.current) return;
          const active = generation.current;
          const actor = me?.id ?? null;
          invalidateReview(); setError(""); setBusy(true); sending.current = true;
          void reviewDirectoryApproval(requestId).then((result) => {
            verifyApproval(result.request, requestId);
            if (result.preview && (result.preview.user.id !== result.request.user.id ||
              !sameChanges(result.request.changes, result.preview.changes))) {
              throw new DirectoryApiError("最新確認と保存済み申請が一致しません。承認できません。", 409);
            }
            if (active !== generation.current) return;
            setRequest(result.request);
            setReview(result); setReviewActor(actor); setConfirmed(false); setReviewOpen(true);
          }).catch(async (failure: unknown) => {
            if (active !== generation.current) return;
            setError(directoryError(failure));
            if (!(failure instanceof DirectoryApiError) || failure.status !== 409) return;
            setNeedsCurrentRequest(true);
            try {
              const result = verifyApproval(await getDirectoryApproval(requestId), requestId);
              if (active === generation.current) accept(result);
            } catch (readFailure) {
              if (active === generation.current) setError(`${directoryError(failure)} ${directoryError(readFailure)} 最新確認は再送信しません。元の申請 ID の状況を確認してください。`);
            }
          }).finally(() => {
            sending.current = false;
            setBusy(false);
          });
        }}>最新の DC 情報で承認内容を確認</Button>}
        {access.can_approve && <Button disabled={disabled} onClick={() => { invalidateReview(); setReason(""); setDecision("reject"); }}>この申請を却下</Button>}
        {request.requested_by === me?.id && <Button disabled={disabled} onClick={() => { invalidateReview(); setDecision("cancel"); }}>自分の申請を取り消す</Button>}
      </div>
    </>}
    <Dialog open={reviewOpen} onOpenChange={(_, data) => { if (!data.open) invalidateReview(); }}>
      <DialogSurface className={s.dialog}><DialogBody>
        <DialogTitle>最新情報の確認・承認して実行</DialogTitle>
        <DialogContent className={s.stack}>
          {review && <>
            <p>申請 ID: {review.request.id} / 対象: {review.request.user.account_name} / {review.request.user.id}</p>
            <p>最新確認 DC: {review.preview?.user.domain_controller || "取得できません"}</p>
            <p>最新確認の期限: {timestamp(review.review_expires_at)}</p>
            <p>{review.request.message}</p>
            {review.request.requested_by === me?.id && <MessageBar intent="warning"><MessageBarBody>自分が申請した変更を自己承認します。自己承認は許可されています。</MessageBarBody></MessageBar>}
            {review.preview?.changes.map((change) => {
              const attribute = review.preview?.user.attributes.find((value) => value.name.toLowerCase() === change.name.toLowerCase());
              const hidden = !attribute || attribute.value_state === "write_only" || !!attribute.special_action;
              return <section key={change.name} className={s.card} aria-label={`承認確認 ${change.name}`}>
                <h3 className={s.subheading}>{change.name}</h3>
                {hidden ? <p>機密・専用属性、または未確認のメタデータです。値は表示しません。</p> : <>
                  <p>最新の現在値（{attribute.syntax}）:</p>
                  <pre className={s.value}>{JSON.stringify(attribute.values, null, 2)}</pre>
                  <ProposedChange change={change} />
                </>}
              </section>;
            })}
            {!review.can_approve && <p>この申請を承認できません。基準変更・期限・権限を確認し、必要な場合は新しい申請を作成してください。</p>}
            <p>保存された申請基準・提案と最新 DC の情報をサーバーで照合します。変更・期限切れがあれば実行を拒否します。
              承認するとこの申請の操作 ID で一度実行します。Entra ID 同期は別の処理です。</p>
            <Checkbox label="最新の現在値・変更内容・DC を確認し、承認して実行します" checked={confirmed}
              disabled={!canApprove} onChange={(_, data) => setConfirmed(data.checked === true)} />
          </>}
        </DialogContent>
        <DialogActions>
          <Button onClick={invalidateReview}>閉じる</Button>
          <Button appearance="primary" disabled={!canApprove || !confirmed} onClick={() => void act("approve")}>承認して AD に実行</Button>
        </DialogActions>
      </DialogBody></DialogSurface>
    </Dialog>
    <Dialog open={decision !== null} onOpenChange={(_, data) => { if (!data.open) { setDecision(null); setReason(""); } }}>
      <DialogSurface className={s.dialog}><DialogBody>
        <DialogTitle>{decision === "reject" ? "申請の却下" : "自分の申請の取消"}</DialogTitle>
        <DialogContent className={s.stack}>
          <p>申請 ID: {requestId} / 対象: {request?.user.account_name}</p>
          <p>承認待ちの申請のみ変更できます。AD の更新やロールバックは行いません。</p>
          {decision === "reject" && <Field label="却下理由（任意・2000 文字以内）"><Textarea value={reason} maxLength={2000} onChange={(_, data) => setReason(data.value)} /></Field>}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => { setDecision(null); setReason(""); }}>戻る</Button>
          <Button appearance="primary" disabled={disabled || reason.length > 2000}
            onClick={() => { if (decision) void act(decision); }}>{decision === "reject" ? "却下を確定" : "申請取消を確定"}</Button>
        </DialogActions>
      </DialogBody></DialogSurface>
    </Dialog>
  </section>;
}

function ProposedChange({ change }: { change: AttributeChange }) {
  const s = useDirectoryStyles();
  return <div className={s.stack}>
    <strong>変更後: {change.name}</strong>
    <pre className={s.value}>{JSON.stringify(change.values, null, 2)}</pre>
    {!change.values.length && <p>全値を明示的にクリアします ([])</p>}
    {change.security_descriptor_flags != null && <p>security_descriptor_flags: {change.security_descriptor_flags} / セキュリティ記述子: 無損失 Base64</p>}
  </div>;
}
