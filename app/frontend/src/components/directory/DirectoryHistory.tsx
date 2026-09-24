import { useEffect, useState } from "react";
import { Badge, Button, MessageBar, MessageBarBody, Spinner } from "@fluentui/react-components";
import {
  directoryError, getDirectoryOperation, getDirectoryOperations, Operation, OperationPage,
} from "../../api/directory";
import { checkDirectoryOperation, TrackedOperation } from "../../api/directoryOperations";
import { useDirectoryStyles } from "./DirectoryStyles";
import { PasswordReveal } from "./PasswordReveal";
import { useAuth } from "../../auth/AuthContext";

export const operationLabels: Record<TrackedOperation["state"], string> = {
  submitting: "送信中", pending: "処理待ち", succeeded: "成功", failed: "失敗",
  unknown: "結果不明", rejected: "要求拒否",
};
const actionLabels: Record<Operation["action"], string> = {
  attributes: "属性更新", password: "パスワードリセット", password_change: "本人パスワード変更", rename: "名前変更・移動",
};
const date = (value: string | null) => value ? new Date(value).toLocaleString("ja-JP") : "—";

export function OperationNotice({ item, enabled = true, statusEnabled = enabled }: {
  item: TrackedOperation; enabled?: boolean; statusEnabled?: boolean;
}) {
  const s = useDirectoryStyles();
  const unresolved = item.state === "pending" || item.state === "unknown" || item.state === "submitting";
  return <section className={s.card} aria-label={`操作 ${item.id}`}>
    <MessageBar role={item.state === "succeeded" ? "status" : "alert"}
      intent={item.state === "succeeded" ? "success" : unresolved ? "warning" : "error"}>
      <MessageBarBody>
        {operationLabels[item.state]}: {actionLabels[item.action]} / {item.user.account_name} / {item.user.id}
        <p>操作 ID: {item.id}</p>
        <p>{item.message}</p>
        {item.stale && <p>DC またはバージョンの再確認が必要です。現在のレコードを再読み込みし、変更を最初から確認してください。古い編集は送信しません。</p>}
        {unresolved && <p>未確定の操作です。実行済みの可能性があり、ロールバック済みとは限りません。
          再送信しないでください。この操作 ID の状況と現在のレコードを確認してください。</p>}
        {(item.state === "failed" || item.state === "rejected") &&
          <p>完了を確認できませんでした。現在のレコードを再読み込みしてから、必要な変更を再確認してください。</p>}
        {item.state === "succeeded" && <p>{enabled ? "AD 側の成功応答を確認しました。" : "保存済みの実行結果は成功です。現在の AD 状態を再確認した結果ではありません。"}
          他の DC への複製や Entra ID の同期完了を意味しません。</p>}
      </MessageBarBody>
    </MessageBar>
    {!enabled && <p>上記は以前取得した結果です。{statusEnabled
      ? "変更処理は停止中です。状況確認はサーバーに保存済みの記録だけを取得し、最新の AD 状態は確認しません。"
      : "変更停止中は本人の操作状況を再取得できません。"}
      元の操作 ID を保持し、未確定の操作を再送信しないでください。</p>}
    {item.operation && <AuditRecord operation={item.operation} />}
    <Button disabled={!statusEnabled || item.state === "submitting" || item.checking}
      onClick={() => void checkDirectoryOperation(item.id)}>{item.checking ? "状況を確認中…" : "この操作の状況を確認"}</Button>
    <PasswordReveal item={item} enabled={enabled} />
  </section>;
}
export function AuditRecord({ operation }: { operation: Operation }) {
  const s = useDirectoryStyles();
  return <dl className={s.identity}>
    <dt>操作 ID</dt><dd className={s.value}>{operation.operation_id}</dd>
    <dt>対象 GUID</dt><dd className={s.value}>{operation.user_id}</dd>
    <dt>更新先 DC</dt><dd className={s.value}>{operation.domain_controller || "未記録"}</dd>
    <dt>実行者 UUID</dt><dd className={s.value}>{operation.actor_id}</dd>
    {operation.approval_request_id && <><dt>承認申請 ID</dt><dd className={s.value}>{operation.approval_request_id}</dd></>}
    {operation.requester_id && <><dt>申請者 UUID</dt><dd className={s.value}>{operation.requester_id}</dd></>}
    {operation.approver_id && <><dt>承認者 UUID</dt><dd className={s.value}>{operation.approver_id}</dd></>}
    <dt>操作</dt><dd className={s.value}>{actionLabels[operation.action] ?? operation.action}</dd>
    <dt>対象属性</dt><dd className={s.value}>{operation.attribute_names.join(", ") || "—"}</dd>
    <dt>開始日時</dt><dd className={s.value}>{date(operation.started_at)}</dd>
    <dt>完了日時</dt><dd className={s.value}>{date(operation.completed_at)}</dd>
    <dt>結果</dt><dd className={s.value}>{operationLabels[operation.status] ?? "未対応の結果（要確認）"}</dd>
    {operation.code && <><dt>コード</dt><dd className={s.value}>{operation.code}</dd></>}
  </dl>;
}

export function DirectoryHistory({ userId, refresh, enabled = true }: { userId?: string; refresh: string; enabled?: boolean }) {
  const [reveal, setReveal] = useState<TrackedOperation | null>(null);
  const [openRequest, setOpenRequest] = useState(0);
  return <>
    {/* Native and DB-only histories have separate rows and cursor formats. */}
    <DirectoryHistoryPages key={`${userId}:${refresh}:${enabled}`} userId={userId} enabled={enabled} onReveal={(operation) => { setOpenRequest((value) => value + 1); setReveal({
      id: operation.operation_id, ownerId: operation.actor_id, scope: "operator", action: "password",
      user: { id: operation.user_id, dn: "", account_name: operation.user_id, display_name: "", user_principal_name: null },
      state: operation.status, operation, message: operation.message, stale: false, checking: false,
    }); }} />
    {reveal && <PasswordReveal item={reveal} enabled={enabled} autoOpen openRequest={openRequest} />}
  </>;
}

function DirectoryHistoryPages({ userId, onReveal, enabled }: {
  userId?: string; onReveal: (operation: Operation) => void; enabled: boolean;
}) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const [cursor, setCursor] = useState<string | null>(null);
  const [pages, setPages] = useState<OperationPage[]>([]);
  const [pageIndex, setPageIndex] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [checking, setChecking] = useState<string | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const page = pages[pageIndex];
  const cachedNext = pageIndex + 1 < pages.length;
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError("");
    getDirectoryOperations(userId, cursor, controller.signal)
      .then((data) => { if (!controller.signal.aborted) setPages((current) => [...current, data]); })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) { setError(directoryError(failure)); setRestartRequired(true); }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [userId, cursor, revision]);
  return <section className={s.card} aria-label={userId ? "操作履歴" : "すべての操作履歴"}>
    <h2 className={s.heading}>{userId ? "操作履歴" : "すべての操作履歴（DC 接続不要）"}</h2>
    <p className={s.muted}>監査情報のみを表示します。変更前後の値や認証情報は表示しません。1 ページ最大 50 件です。</p>
    {!enabled && <MessageBar intent="warning"><MessageBarBody>
      <p>変更処理は停止中です。バックエンドに保存済みの v2 履歴だけを表示します。最新の AD 状態は確認しません。</p>
      <p>Windows コネクターだけに保存された旧履歴は停止中に取得しません。結果不明は未確定のまま保持し、操作を再送信しません。履歴の取得にはサーバー側の鍵とデータベース設定が必要です。</p>
    </MessageBarBody></MessageBar>}
    <Button disabled={loading || checking !== null} onClick={() => {
      setPages([]); setPageIndex(0); setCursor(null); setLoading(true);
      setError(""); setRestartRequired(false); setRevision((value) => value + 1);
    }}>履歴を更新</Button>
    {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
    {restartRequired && <p>履歴を更新して最初から取得してください。古い継続カーソルは再送信しません。</p>}
    {loading && <Spinner label="履歴を読み込み中…" />}
    {page && !page.items.length && <p>操作履歴はありません。</p>}
    <div className={s.stack}>
      {page?.items.map((operation) => <article className={s.card} key={operation.operation_id}>
        <Badge appearance="tint">{operationLabels[operation.status] ?? "未対応の結果（要確認）"}</Badge>
        <AuditRecord operation={operation} />
        {operation.action === "password" && operation.status === "succeeded" && operation.actor_id === me?.id &&
          me.roles?.includes("directory_operator") && <Button disabled={!enabled} onClick={() => onReveal(operation)}>
            履歴の一時パスワード表示を確認
          </Button>}
        {(operation.status === "pending" || operation.status === "unknown") && <p>未確定です。再送信せず操作状況と現在のレコードを確認してください。</p>}
        <Button disabled={checking !== null || loading} onClick={() => {
          setChecking(operation.operation_id);
          setError("");
          void getDirectoryOperation(operation.operation_id).then((result) => {
            if (result.operation_id !== operation.operation_id || result.user_id !== operation.user_id) {
              setError("操作の応答が対象と一致しません。履歴を再読み込みしてください。");
              return;
            }
            setPages((current) => current.map((cached) => ({ ...cached,
              items: cached.items.map((item) => item.operation_id === result.operation_id ? result : item) })));
          }).catch((failure: unknown) => setError(directoryError(failure)))
            .finally(() => setChecking(null));
        }}>履歴の操作状況を確認</Button>
      </article>)}
    </div>
    <div className={s.row}>
      <Button disabled={loading || checking !== null || pageIndex <= 0}
        onClick={() => setPageIndex((index) => index - 1)}>履歴の前のページ</Button>
      <span>ページ {pageIndex + 1}</span>
      <Button disabled={loading || checking !== null || (!cachedNext && (!page?.next_cursor || restartRequired))}
        onClick={() => {
          if (cachedNext) setPageIndex((index) => index + 1);
          else if (page?.next_cursor && !restartRequired) {
            setLoading(true); setPageIndex((index) => index + 1); setCursor(page.next_cursor);
          }
        }}>履歴の次のページ</Button>
    </div>
    <p className={s.muted}>訪問済みのページはキャッシュを表示します。履歴を更新すると最初のページから取得し直します。</p>
  </section>;
}
