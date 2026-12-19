import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { Button, Checkbox, Field, Input, MessageBar, MessageBarBody, Spinner } from "@fluentui/react-components";
import { DirectoryAccess, OwnDirectoryUser, directoryError, getOwnDirectoryUser } from "../api/directory";
import { directoryOperationSnapshot, hasUnresolvedOperation, runOwnPasswordChange, subscribeDirectoryOperations } from "../api/directoryOperations";
import { validateEdit, validateOwnPassword } from "../api/directoryValidation";
import { useAuth } from "../auth/AuthContext";
import { DirectoryAccessGate } from "../components/directory/DirectoryAccess";
import { OperationNotice } from "../components/directory/DirectoryHistory";
import { useDirectoryStyles } from "../components/directory/DirectoryStyles";

export default function AccountPassword() {
  return <DirectoryAccessGate>{(access) => <OwnPassword access={access} />}</DirectoryAccessGate>;
}

function OwnPassword({ access }: { access: DirectoryAccess }) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const [user, setUser] = useState<OwnDirectoryUser | null>(null);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [revision, setRevision] = useState(0);
  const live = useRef(0);
  const sending = useRef(false);
  const allOperations = useSyncExternalStore(subscribeDirectoryOperations, directoryOperationSnapshot);
  const operations = allOperations.filter((item) => item.ownerId === me?.id && item.scope === "self");
  const successes = operations.filter((item) => item.state === "succeeded").map((item) => item.id).join(",");
  const clear = () => { setCurrent(""); setNext(""); setConfirmation(""); setConfirmed(false); };
  useEffect(() => {
    const generation = ++live.current;
    const controller = new AbortController();
    clear(); setUser(null); setError(""); setAttempted(false);
    if (access.enabled && access.can_self_service) {
      setLoading(true);
      getOwnDirectoryUser(controller.signal)
        .then((result) => { if (!controller.signal.aborted) setUser(result); })
        .catch((failure: unknown) => { if (!controller.signal.aborted) setError(directoryError(failure)); })
        .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    }
    return () => { controller.abort(); if (live.current === generation) live.current++; };
  }, [me?.id, access.enabled, access.can_self_service, revision, successes]);
  const validation = validateOwnPassword(current, next, confirmation);
  const blocked = !user || busy || loading || attempted || hasUnresolvedOperation(user.id);
  return <div className={s.root}>
    <h1 className={s.heading}>自分の AD パスワードを変更</h1>
    <p>対象はサーバーがサインイン中の Entra ID と AD の SID を照合して決定します。別のユーザー・UPN・SID は指定できません。</p>
    <p>現在の AD パスワードが必要です。TAP 発行や管理者によるリセットではありません。AD 保存・他の DC への複製・Entra ID 同期は別の処理です。</p>
    {!access.enabled && <MessageBar intent="warning"><MessageBarBody>AD パスワード変更は無効です。管理者によるセットアップが必要です。</MessageBarBody></MessageBar>}
    {access.enabled && !access.can_self_service && <MessageBar intent="warning"><MessageBarBody>
      自分の AD パスワード変更を利用できません。開発用認証・クラウド専用アカウント・未対応コネクターなどの状態を管理者に確認してください。
    </MessageBarBody></MessageBar>}
    {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
    {loading && <Spinner label="自分の AD アカウントを照合中…" />}
    {access.enabled && access.can_self_service && <Button disabled={busy || loading} onClick={() => {
      clear(); setRevision((value) => value + 1);
    }}>本人の現在情報を再読み込み</Button>}
    {user && <section className={s.card} aria-label="本人の AD アカウント">
      <h2 className={s.heading}>{user.display_name} / {user.account_name}</h2>
      <p>UPN: {user.user_principal_name || "未設定"}</p><p className={s.value}>{user.dn}</p>
      <p>GUID: {user.id} / 取得元 DC: {user.domain_controller || "未報告"}</p>
      <form autoComplete="off" className={s.stack} onSubmit={(event) => {
        event.preventDefault();
        if (!me || !user || blocked || sending.current || !confirmed) return;
        const invalid = validation || validateEdit({ action: "password" }, user.version);
        if (invalid) { setError(invalid); return; }
        const passwords = { current_password: current, new_password: next, new_password_confirmation: confirmation };
        const generation = live.current;
        sending.current = true;
        flushSync(() => { clear(); setBusy(true); setAttempted(true); setError(""); });
        void runOwnPasswordChange(user, me.id, passwords)
          .catch((failure: unknown) => { if (live.current === generation) setError(directoryError(failure)); })
          .finally(() => { sending.current = false; setBusy(false); });
      }}>
        <Field label="現在の AD パスワード" required>
          <Input aria-label="現在の AD パスワード" type="password" autoComplete="off" value={current} maxLength={512}
            disabled={blocked} onChange={(_, data) => setCurrent(data.value)} />
        </Field>
        <Field label="新しい AD パスワード" required>
          <Input aria-label="新しい AD パスワード" type="password" autoComplete="new-password" value={next} maxLength={512}
            disabled={blocked} onChange={(_, data) => setNext(data.value)} />
        </Field>
        <Field label="新しい AD パスワード（確認）" required>
          <Input aria-label="新しい AD パスワード（確認）" type="password" autoComplete="new-password" value={confirmation} maxLength={512}
            disabled={blocked} onChange={(_, data) => setConfirmation(data.value)} />
        </Field>
        {confirmation && validation && <p role="alert">{validation}</p>}
        <Checkbox checked={confirmed} disabled={blocked} label="自分の AD パスワードを変更することを確認しました"
          onChange={(_, data) => setConfirmed(data.checked === true)} />
        <Button type="submit" appearance="primary" disabled={blocked || !confirmed || !!validation}>確認して自分のパスワードを変更</Button>
      </form>
      {attempted && <p>入力したパスワードは消去しました。結果を確認し、必要な場合は本人の現在情報を再読み込みしてください。結果未確定の変更は再送信しません。</p>}
    </section>}
    {operations.map((item) => <OperationNotice key={item.id} item={item} enabled={access.enabled} />)}
  </div>;
}
