import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Button, Field, Input, MessageBar, MessageBarBody, Spinner } from "@fluentui/react-components";
import { Link } from "react-router-dom";
import {
  DirectoryEdit, DirectoryStatus, UserDetail, UserPage, directoryError,
  getDirectoryStatus, getDirectoryUser, getDirectoryUsers, getOwnDirectoryUser,
} from "../api/directory";
import {
  directoryOperationSnapshot, hasUnresolvedOperation, runDirectoryEdit, subscribeDirectoryOperations,
} from "../api/directoryOperations";
import { needsDirectoryApproval, validateAttribute, validateEdit } from "../api/directoryValidation";
import { approvalSubmissionSnapshot, hasUncertainApprovalSubmission, subscribeApprovalSubmissions, submitDirectoryApproval } from "../api/directoryApprovals";
import { useAuth } from "../auth/AuthContext";
import { DirectoryAccessGate } from "../components/directory/DirectoryAccess";
import { DirectoryApprovalsContent } from "./DirectoryApprovals";
import { directoryEditForConnector, directoryUserForEditor } from "../api/directoryValues";
import { AttributeEditor } from "../components/directory/AttributeEditor";
import { DirectoryActions } from "../components/directory/DirectoryActions";
import { DirectoryHistory, OperationNotice } from "../components/directory/DirectoryHistory";
import { useDirectoryStyles } from "../components/directory/DirectoryStyles";

export default function Directory() {
  return <DirectoryAccessGate>{(access) => access.is_operator ? <DirectoryOperator enabled={access.enabled} selfEnabled={access.enabled && access.can_self_service} />
    : access.can_approve ? <DirectoryApprovalsContent access={access} /> : <p role="alert">この画面を表示する権限がありません</p>}</DirectoryAccessGate>;
}
function DirectoryOperator({ enabled, selfEnabled }: { enabled: boolean; selfEnabled: boolean }) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const [ownUserId, setOwnUserId] = useState<string | null>(null);
  const [selfError, setSelfError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setOwnUserId(null); setSelfError("");
    if (!selfEnabled) return () => controller.abort();
    getOwnDirectoryUser(controller.signal).then((user) => { if (!controller.signal.aborted) setOwnUserId(user.id); })
      .catch((failure: unknown) => { if (!controller.signal.aborted) setSelfError(directoryError(failure)); });
    return () => controller.abort();
  }, [me?.id, selfEnabled]);
  const [status, setStatus] = useState<DirectoryStatus | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const [showHistory, setShowHistory] = useState(false);
  const statusRequest = useRef<AbortController | null>(null);
  const operations = useSyncExternalStore(subscribeDirectoryOperations, directoryOperationSnapshot)
    .filter((item) => item.ownerId === me?.id && item.scope === "operator");
  const submissions = useSyncExternalStore(subscribeApprovalSubmissions, approvalSubmissionSnapshot)
    .filter((item) => item.actorId === me?.id);
  const outcomes = operations.map((item) => `${item.id}:${item.state}`).join(",");
  const refreshStatus = useCallback(() => {
    statusRequest.current?.abort();
    const controller = new AbortController();
    statusRequest.current = controller;
    void getDirectoryStatus(controller.signal)
      .then((data) => { if (!controller.signal.aborted) { setStatus(data); setError(""); } })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) setError(directoryError(failure));
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
  }, []);
  useEffect(() => {
    refreshStatus();
    return () => statusRequest.current?.abort();
  }, [refreshStatus]);
  useEffect(() => {
    if (outcomes && !outcomes.includes(":submitting")) refreshStatus();
  }, [outcomes, refreshStatus]);
  const changesEnabled = enabled && status?.enabled !== false;
  return <div className={s.root}>
    <h1 className={s.heading}>Active Directory</h1>
    <p className={s.muted}>
      オンプレミス Active Directory のユーザー管理（directory_operator 専用。管理者権限だけでは操作できません）。
      接続先 DC への保存・他の DC への複製・Entra ID への同期は別の処理です。反映時間は保証されません。
    </p>
    <Link to="/directory/approvals">AD 変更申請・承認{changesEnabled ? "と永続履歴（DC 接続不要）" : "と保存済み履歴（変更停止中）"}</Link>
    {submissions.map((item) => <section key={item.id} className={s.card} aria-label={`変更申請 ${item.id}`}>
      <p>申請 ID: {item.id} / 対象 GUID: {item.userId}</p><p role="status">{item.message}</p>
      <Link to={`/directory/approvals?request=${encodeURIComponent(item.id)}`}>この申請の状況を確認</Link>
    </section>)}
    {operations.length > 0 && <section className={s.stack} aria-label="このセッションの操作結果">
      <h2 className={s.heading}>このセッションの操作結果</h2>
      {operations.map((operation) => <OperationNotice key={operation.id} item={operation} enabled={changesEnabled} statusEnabled />)}
    </section>}
    {loading && <Spinner label="Active Directory の構成を確認中…" />}
    {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
    {(!enabled || (status && (!status.enabled || !status.available))) && <section className={s.card}>
      <h2 className={s.heading}>{!changesEnabled ? "Active Directory の変更処理は停止中です" : "Active Directory に接続できません"}</h2>
      <p>{status?.message}</p>
      {changesEnabled
        ? <p>認証・Windows コネクター・接続権限を管理者に確認してください。ユーザー取得・変更操作は実行しません。</p>
        : <p>権限のある保存済み履歴だけを参照できます。ユーザー照会・最新確認・却下・取消・パスワード表示も無効です。
          保存済み履歴にはサーバー側の鍵とデータベース設定が必要ですが、Windows コネクターの設定・接続は不要です。</p>}
    </section>}
    <div className={s.row}>
      <Button disabled={loading} onClick={() => {
        setLoading(true); setRevision((value) => value + 1); refreshStatus();
      }}>接続状態を再確認</Button>
      <Button onClick={() => setShowHistory((value) => !value)}>
        {showHistory ? "全体の操作履歴を閉じる" : "DC 接続なしで操作履歴を確認"}
      </Button>
    </div>
    {showHistory && <DirectoryHistory refresh={outcomes} enabled={changesEnabled} />}
    {enabled && status?.enabled && status.available && !loading && <>
      <section className={s.card} aria-label="DC の接続状態">
        {error && <p>接続状態を確認できません。以下は最後に確認した接続先です。ユーザーの取得・変更は無効です。</p>}
        <p>現在の接続先 DC（状態取得時点）: {status.active_domain_controller || "未報告"}</p>
        <p>自動切替: {status.failover_enabled ? "有効" : "無効（単一 DC）"}</p>
        {!error && <MessageBar intent={status.degraded ? "warning" : "info"}><MessageBarBody>{status.message}</MessageBarBody></MessageBar>}
        <p>接続先の切替を検出すると編集中の内容と検索キャッシュを破棄します。選択したレコードを再読み込みして変更内容を再確認してください。
          更新先 DC はレコード・操作履歴で確認できます。未確定の更新は別の DC にも自動再送しません。</p>
      </section>
      {selfError && <p>代理リセットの本人照合: {selfError} 属性・申請履歴とは別に、本人照合できるまで代理リセットは無効です。</p>}
      <DirectoryUsers key={revision} activeDc={status.active_domain_controller} available={!error} ownUserId={ownUserId} onReadComplete={refreshStatus} />
    </>}
  </div>;
}

function DirectoryUsers({ activeDc, available, ownUserId, onReadComplete }: {
  activeDc?: string | null; available: boolean; ownUserId: string | null; onReadComplete: () => void;
}) {
  const s = useDirectoryStyles();
  const [input, setInput] = useState("");
  const [search, setSearch] = useState({ q: "", revision: 0 });
  const [cursor, setCursor] = useState<string | null>(null);
  const [pages, setPages] = useState<UserPage[]>([]);
  const [pageIndex, setPageIndex] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [restartRequired, setRestartRequired] = useState(false);
  const [searchDc, setSearchDc] = useState(activeDc);
  const page = pages[pageIndex];
  const cachedNext = pageIndex + 1 < pages.length;
  useEffect(() => {
    if (searchDc === activeDc) return;
    setPages([]); setPageIndex(0); setCursor(null); setLoading(true);
    setError(""); setRestartRequired(false); setSearchDc(activeDc);
    setSearch((current) => ({ ...current, revision: current.revision + 1 }));
  }, [activeDc, searchDc]);
  useEffect(() => {
    if (searchDc !== activeDc) return;
    const controller = new AbortController();
    setLoading(true); setError("");
    getDirectoryUsers(search.q, cursor, controller.signal)
      .then((data) => { if (!controller.signal.aborted) setPages((current) => [...current, data]); })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) { setError(directoryError(failure)); setRestartRequired(true); }
      })
      .finally(() => { if (!controller.signal.aborted) { setLoading(false); onReadComplete(); } });
    return () => controller.abort();
  }, [search, cursor, activeDc, searchDc, onReadComplete]);
  const startSearch = (q: string) => {
    setSelected(null); setPages([]); setPageIndex(0); setCursor(null);
    setLoading(true); setError(""); setRestartRequired(false); setInput(q);
    setSearch((current) => ({ q, revision: current.revision + 1 }));
  };
  return <div className={s.columns}>
    <section className={s.card} aria-label="ユーザー一覧">
      <h2 className={s.heading}>ユーザー検索</h2>
      <form className={s.stack} onSubmit={(event) => {
        event.preventDefault();
        if (!available) return;
        if (input.trim().length > 100) { setError("検索語は 100 文字以内で入力してください。"); return; }
        startSearch(input.trim());
      }}>
        <Field label="ユーザー検索語（任意・100 文字以内）" hint="空欄でも検索できます。各ページ最大 50 件です。">
          <Input value={input} maxLength={100} disabled={!available} onChange={(_, data) => setInput(data.value)} />
        </Field>
        <Button type="submit" disabled={!available}>ユーザーを検索</Button>
      </form>
      {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {restartRequired && <p>検索を最初からやり直してください。前のページは保存済みの表示で、古い継続カーソルは再送信しません。</p>}
      <Button disabled={loading || !available} onClick={() => startSearch(search.q)}>検索を最初からやり直す</Button>
      {loading && <Spinner label="ユーザーを検索中…" />}
      {page && !page.items.length && <p>一致するユーザーはありません。</p>}
      <ul className={s.list}>
        {page?.items.map((user) => <li key={user.id}>
          <Button className={s.userButton} disabled={!available} appearance={selected === user.id ? "primary" : "secondary"}
            aria-pressed={selected === user.id} onClick={() => setSelected(user.id)}>
            <span>{user.display_name || user.account_name}<br />{user.account_name}<br />{user.user_principal_name || "UPN 未設定"}</span>
          </Button>
        </li>)}
      </ul>
      <div className={s.row}>
        <Button disabled={!available || loading || pageIndex <= 0} onClick={() => {
          setSelected(null); setPageIndex((index) => index - 1);
        }}>ユーザーの前のページ</Button>
        <span>ページ {pageIndex + 1}</span>
        <Button disabled={!available || loading || (!cachedNext && (!page?.next_cursor || restartRequired))} onClick={() => {
          if (cachedNext) { setSelected(null); setPageIndex((index) => index + 1); }
          else if (page?.next_cursor && !restartRequired) {
            setSelected(null); setLoading(true); setPageIndex((index) => index + 1); setCursor(page.next_cursor);
          }
        }}>ユーザーの次のページ</Button>
      </div>
      <p className={s.muted}>訪問済みのページはこの検索中のキャッシュを表示します。最新の一覧が必要な場合は検索を最初からやり直してください。</p>
      <p className={s.muted}>対象変更・再検索・再読み込み時は、未送信の編集とパスワードを破棄します。</p>
    </section>
    {selected ? <DirectoryUser key={selected} userId={selected} activeDc={activeDc} available={available}
      ownUserId={ownUserId} onReadComplete={onReadComplete} /> : <section className={s.card}><p>管理するユーザーを選択してください。</p></section>}
  </div>;
}

function DirectoryUser({ userId, activeDc, available, ownUserId, onReadComplete }: {
  userId: string; activeDc?: string | null; available: boolean; ownUserId: string | null; onReadComplete: () => void;
}) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const operations = useSyncExternalStore(subscribeDirectoryOperations, directoryOperationSnapshot);
  useSyncExternalStore(subscribeApprovalSubmissions, approvalSubmissionSnapshot);
  const success = operations.filter((item) => item.user.id === userId && item.state === "succeeded").map((item) => item.id).join(",");
  const historyRefresh = operations.filter((item) => item.user.id === userId).map((item) => `${item.id}:${item.state}`).join(",");
  const [user, setUser] = useState<UserDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [attempted, setAttempted] = useState(false);
  const [dcChanged, setDcChanged] = useState(false);
  const observedDc = useRef(activeDc);
  const submitting = useRef(false);
  const mounted = useRef(true);
  const blocked = !available || attempted || dcChanged || hasUnresolvedOperation(userId) ||
    hasUncertainApprovalSubmission(userId, me?.id ?? "") ||
    !!(user?.domain_controller && activeDc && user.domain_controller !== activeDc);
  useEffect(() => {
    if (observedDc.current !== activeDc) { observedDc.current = activeDc; setDcChanged(true); }
  }, [activeDc]);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError("");
    getDirectoryUser(userId, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        if (data.id !== userId) { setError("取得したユーザーが選択対象と一致しません。再読み込みしてください。"); return; }
        setUser(directoryUserForEditor(data)); setAttempted(false); setDcChanged(false); submitting.current = false;
      })
      .catch((failure: unknown) => { if (!controller.signal.aborted) setError(directoryError(failure)); })
      .finally(() => { if (!controller.signal.aborted) { setLoading(false); onReadComplete(); } });
    return () => controller.abort();
  }, [userId, revision, success, onReadComplete]);
  const submit = (edit: DirectoryEdit) => {
    if (!me || !user || loading || blocked || submitting.current) return;
    if (edit.action === "password" && (!ownUserId || ownUserId === user.id)) {
      setError("代理リセットの本人照合ができないか、自分のアカウントが選択されています。本人のパスワード変更を使用してください。"); return;
    }
    const error = validateEdit(edit, user.version) ?? (edit.action === "attributes"
      ? edit.changes.map((change) => {
        const attribute = user.attributes.find((item) => item.name === change.name);
        return attribute ? validateAttribute(attribute, change.values) : "スキーマにない属性は変更できません。";
      }).find((message) => message !== null) : null);
    if (error) { setError(error); return; }
    let connectorEdit: DirectoryEdit;
    try {
      connectorEdit = directoryEditForConnector(user.attributes, edit);
      const transportError = validateEdit(connectorEdit, user.version);
      if (transportError) { setError(transportError); return; }
    } catch (failure) {
      setError(directoryError(failure));
      return;
    }
    submitting.current = true;
    setAttempted(true); setError("");
    const request = connectorEdit.action === "attributes" && needsDirectoryApproval(user.attributes, connectorEdit.changes)
      ? submitDirectoryApproval(user, user.version, connectorEdit, me.id)
      : runDirectoryEdit(user, user.version, connectorEdit, me.id);
    void request.catch((failure: unknown) => {
      if (mounted.current) setError(directoryError(failure));
    }).finally(() => { if (mounted.current) submitting.current = false; });
  };
  return <div className={s.stack}>
    <section className={s.card} aria-label="選択したユーザー">
      <h2 className={s.heading}>選択したユーザー</h2>
      <Button disabled={!available || loading || operations.some((item) => item.user.id === userId && item.state === "submitting")}
        onClick={() => setRevision((value) => value + 1)}>現在のレコードを再読み込み（編集を破棄）</Button>
      {loading && <Spinner label="ユーザー情報を読み込み中…" />}
      {user && (loading || error) && <p>以下は前回取得したレコードです。再取得が完了するまで変更できません。</p>}
      {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {user && <dl className={s.identity}>
        <dt>表示名</dt><dd className={s.value}>{user.display_name}</dd>
        <dt>アカウント名</dt><dd className={s.value}>{user.account_name}</dd>
        <dt>UPN</dt><dd className={s.value}>{user.user_principal_name || "未設定"}</dd>
        <dt>DN</dt><dd className={s.value}>{user.dn}</dd>
        <dt>GUID</dt><dd className={s.value}>{user.id}</dd>
        <dt>取得元 DC</dt><dd className={s.value}>{user.domain_controller || "未報告"}</dd>
        <dt>更新確認</dt><dd>取得元 DC に結び付いた確認情報を保持しています。切替・期限切れ時は再取得が必要です。</dd>
      </dl>}
      {blocked && <p>変更操作は無効です。操作状況を確認し、現在のレコードを再読み込みしてください。未確定の操作は再送信しないでください。</p>}
    </section>
    {user && <div className={s.stack}>
      <DirectoryActions user={user} ownUserId={ownUserId} disabled={loading || blocked || !!error} onSubmit={submit} />
      <AttributeEditor user={user} disabled={loading || blocked || !!error} onSubmit={submit} />
    </div>}
    <DirectoryHistory userId={userId} refresh={`${historyRefresh}:${revision}`} />
  </div>;
}
