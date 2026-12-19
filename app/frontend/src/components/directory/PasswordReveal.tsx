import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Button, Checkbox, Dialog, DialogActions, DialogBody, DialogContent, DialogSurface, DialogTitle, Field, Input } from "@fluentui/react-components";
import { revealDirectoryPassword } from "../../api/directory";
import { claimPasswordReveal, directoryOperationSnapshot, passwordRevealClaimed, subscribeDirectoryOperations, TrackedOperation } from "../../api/directoryOperations";
import { useAuth } from "../../auth/AuthContext";
import { useDirectoryStyles } from "./DirectoryStyles";

export function PasswordReveal({ item, enabled = true, autoOpen = false, openRequest = 0 }: {
  item: TrackedOperation; enabled?: boolean; autoOpen?: boolean; openRequest?: number;
}) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  useSyncExternalStore(subscribeDirectoryOperations, directoryOperationSnapshot);
  const [open, setOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [secret, setSecret] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const close = () => { generation.current++; setSecret(""); setConfirmed(false); setOpen(false); setBusy(false); };
  useEffect(() => {
    close(); setError(""); setOpen(autoOpen && enabled);
    return () => { generation.current++; };
  }, [me?.id, item.id, enabled, autoOpen, openRequest]);
  const eligible = me?.id === item.ownerId && !!me?.roles?.includes("directory_operator") &&
    item.action === "password" && item.state === "succeeded" && item.scope === "operator";
  const expired = !!item.revealExpiresAt && Date.parse(item.revealExpiresAt) <= Date.now();
  const claimed = item.revealAttempted || passwordRevealClaimed(item.id, me?.id ?? "");
  if (!eligible) return null;
  return <>
    <p>一時パスワードは実行した本人だけが期限内に一度表示できます。次回ログオン時に変更が必要です。</p>
    {item.revealExpiresAt && <p>表示期限: {new Date(item.revealExpiresAt).toLocaleString("ja-JP")}</p>}
    <Button disabled={!enabled || claimed || item.revealAvailable === false || expired}
      onClick={() => { setError(""); setConfirmed(false); setOpen(true); }}>一時パスワードを一度だけ表示</Button>
    {claimed && !open && <p>一回限りの表示を要求済みです。通信途絶や画面を閉じた場合も再取得できません。再リセットは行いません。</p>}
    {expired && <p>表示期限を過ぎています。</p>}
    <Dialog open={open && enabled} onOpenChange={(_, data) => { if (!data.open) close(); }}>
      <DialogSurface className={s.dialog}><DialogBody>
        <DialogTitle>一時パスワードの一回限りの表示</DialogTitle>
        <DialogContent className={s.stack}>
          <p>対象: {item.user.account_name} / {item.user.id}</p><p>操作 ID: {item.id}</p>
          <p>この表示は一度だけです。通信結果を受信できなくても再表示できません。閉じる・画面移動で消去し、自動コピー・履歴への保存は行いません。</p>
          {!claimed && <Checkbox checked={confirmed} label="一回限りの表示と消去を理解しました"
            onChange={(_, data) => setConfirmed(data.checked === true)} />}
          {secret && enabled && <Field label="一時 AD パスワード"><Input aria-label="一時 AD パスワード" readOnly type="text" autoComplete="off" value={secret} /></Field>}
          {claimed && !secret && !busy && !error && <p>この操作の一回限りの表示は要求済みです。再取得は行いません。</p>}
          {error && <p role="alert">{error}</p>}
          {busy && <p role="status">一回限りの表示を要求中…</p>}
        </DialogContent>
        <DialogActions>
          <Button onClick={close}>閉じて消去</Button>
          {!claimed && <Button appearance="primary" disabled={!enabled || busy || !confirmed} onClick={() => {
            if (!enabled || !confirmed || !me || !claimPasswordReveal(item.id, me.id, item)) {
              setError("表示権限・期限または実行結果を確認できません。再リセットは行いません。"); return;
            }
            const active = generation.current;
            setBusy(true);
            void revealDirectoryPassword(item.id).then((result) => {
              if (active !== generation.current) return;
              if (result.operation_id !== item.id || !result.temporary_password) throw new Error("Invalid reveal response");
              setSecret(result.temporary_password);
            }).catch(() => {
              if (active === generation.current) setError("一時パスワードを表示できませんでした。実行者・期限・一回限りの制限、または通信結果を確認できません。再取得・自動再リセットは行いません。");
            }).finally(() => { if (active === generation.current) setBusy(false); });
          }}>確認して一度だけ取得</Button>}
        </DialogActions>
      </DialogBody></DialogSurface>
    </Dialog>
  </>;
}
