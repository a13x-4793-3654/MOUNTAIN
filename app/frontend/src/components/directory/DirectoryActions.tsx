import { useEffect, useState } from "react";
import {
  Button, Checkbox, Dialog, DialogActions, DialogBody, DialogContent, DialogSurface,
  DialogTitle, Field, Input, MessageBar, MessageBarBody,
} from "@fluentui/react-components";
import { DirectoryEdit, UserDetail } from "../../api/directory";
import { validateEdit } from "../../api/directoryValidation";
import { useDirectoryStyles } from "./DirectoryStyles";
import { Link } from "react-router-dom";
import { CloudRecoveryActions } from "./CloudRecoveryActions";

export function DirectoryActions({ user, disabled, ownUserId, onSubmit }: {
  user: UserDetail; disabled: boolean; ownUserId: string | null; onSubmit: (edit: DirectoryEdit) => void;
}) {
  const s = useDirectoryStyles();
  const [passwordOpen, setPasswordOpen] = useState(false);
  const [renameOpen, setRenameOpen] = useState(false);
  const [cloudEnabled, setCloudEnabled] = useState<boolean | null>(null);
  useEffect(() => {
    if (disabled) { setPasswordOpen(false); setRenameOpen(false); }
  }, [disabled]);
  return <section className={s.card}>
    <h2 className={s.heading}>専用操作</h2>
    <p className={s.muted}>既存のパスワードは取得できません。名前・移動先 DN・パスワードは汎用属性更新とは別の操作です。</p>
    <p className={s.muted}>これらの専用操作の権限は AD が実行時に確認します。属性の書き込み権限だけでは判定しません。</p>
    <div className={s.row}>
      {cloudEnabled !== true && <Button disabled={disabled || cloudEnabled !== false || !ownUserId || ownUserId === user.id} onClick={() => setPasswordOpen(true)}>AD パスワードをリセット</Button>}
      <Button disabled={disabled} onClick={() => setRenameOpen(true)}>名前変更・移動</Button>
    </div>
    {(!ownUserId || ownUserId === user.id) && <p>{ownUserId ? "自分のアカウントは代理リセットできません。" : "本人 AD アカウントを照合できないため、代理リセットは無効です。"}
      <Link to="/account/password">自分の AD パスワード変更へ</Link></p>}
    <PasswordDialog open={passwordOpen} user={user} disabled={disabled || cloudEnabled !== false || !ownUserId || ownUserId === user.id} close={() => setPasswordOpen(false)} onSubmit={onSubmit} />
    <CloudRecoveryActions key={user.id} user={user} disabled={disabled} onModeChange={setCloudEnabled} />
    <RenameDialog open={renameOpen} user={user} disabled={disabled} close={() => setRenameOpen(false)} onSubmit={onSubmit} />
  </section>;
}
function PasswordDialog({ open, user, disabled, close, onSubmit }: {
  open: boolean; user: UserDetail; disabled: boolean; close: () => void; onSubmit: (edit: DirectoryEdit) => void;
}) {
  const s = useDirectoryStyles();
  const [confirmed, setConfirmed] = useState(false);
  useEffect(() => {
    if (!open || disabled) { setConfirmed(false); if (disabled && open) close(); }
  }, [open, disabled]);
  const error = validateEdit({ action: "password" }, user.version);
  const clearAndClose = () => { setConfirmed(false); close(); };
  return <Dialog open={open} onOpenChange={(_, data) => { if (!data.open) clearAndClose(); }}>
    <DialogSurface className={s.dialog}>
      <form autoComplete="off" onSubmit={(event) => {
        event.preventDefault();
        if (disabled || !confirmed || error) return;
        const edit: DirectoryEdit = { action: "password" };
        clearAndClose();
        onSubmit(edit);
      }}>
        <DialogBody>
          <DialogTitle>AD パスワードのリセット</DialogTitle>
          <DialogContent className={s.stack}>
            <p>対象: {user.account_name} / {user.user_principal_name || "UPN 未設定"}</p>
            <p className={s.value}>{user.dn}</p>
            <p>GUID: {user.id} / 取得元 DC: {user.domain_controller || "未報告"}</p>
            <MessageBar intent="warning"><MessageBarBody>
              オンプレミス AD のパスワードをリセットします。TAP の発行ではありません。
              既存のパスワードは取得できません。接続先 DC への保存・他の DC への複製・Entra ID の同期は別の処理です。
            </MessageBarBody></MessageBar>
            <p>サーバーがランダムな一時パスワードを生成し、次回ログオン時の変更を必須にします。任意のパスワードは指定できません。
              成功を確認した後、実行した本人だけが一度表示できます。</p>
            {error && <p role="alert">{error}</p>}
            <Checkbox label="本人・対象を確認し、AD パスワードのリセットに同意します" checked={confirmed}
              disabled={disabled} onChange={(_, data) => setConfirmed(data.checked === true)} />
          </DialogContent>
          <DialogActions>
            <Button onClick={clearAndClose}>キャンセル</Button>
            <Button type="submit" appearance="primary"
              disabled={disabled || !confirmed || !!error}>確認してパスワードをリセット</Button>
          </DialogActions>
        </DialogBody>
      </form>
    </DialogSurface>
  </Dialog>;
}
function RenameDialog({ open, user, disabled, close, onSubmit }: {
  open: boolean; user: UserDetail; disabled: boolean; close: () => void; onSubmit: (edit: DirectoryEdit) => void;
}) {
  const s = useDirectoryStyles();
  const [name, setName] = useState("");
  const [parent, setParent] = useState("");
  const [review, setReview] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  useEffect(() => {
    if (!open || disabled) { setName(""); setParent(""); setReview(false); setConfirmed(false); }
  }, [open, disabled]);
  const edit: DirectoryEdit = {
    action: "rename", ...(name ? { new_name: name } : {}), ...(parent ? { new_parent_dn: parent } : {}),
  };
  const error = validateEdit(edit, user.version);
  return <Dialog open={open} onOpenChange={(_, data) => { if (!data.open) close(); }}>
    <DialogSurface className={s.dialog}>
      <DialogBody>
        <DialogTitle>名前変更・移動{review ? "の確認" : ""}</DialogTitle>
        <DialogContent className={s.stack}>
          <p>対象: {user.account_name}</p>
          <p className={s.value}>現在の DN: {user.dn}</p>
          <p>GUID: {user.id} / 取得元 DC: {user.domain_controller || "未報告"}</p>
          <p>名前・移動先の少なくとも一方が必要です。空欄の項目は変更しません。アカウント名・UPN の変更とは別です。</p>
          {review ? <>
            <p className={s.value}>新しい名前: {name || "変更しない"}</p>
            <p className={s.value}>移動先の親 DN: {parent || "変更しない"}</p>
            <p>移動によって適用ポリシーや権限が変わる場合があります。Entra ID 同期の完了時刻は保証されません。</p>
            <Checkbox checked={confirmed} label="対象と名前・移動先を確認しました"
              onChange={(_, data) => setConfirmed(data.checked === true)} />
          </> : <>
            <Field label="新しい名前（任意）" hint="CN の値のみ。完全な DN や CN= 接頭辞ではありません。">
              <Input value={name} maxLength={256} disabled={disabled} onChange={(_, data) => setName(data.value)} />
            </Field>
            <Field label="移動先の親 DN（任意）" hint="例: OU=People,DC=example,DC=test。特殊文字は \ でエスケープします。">
              <Input value={parent} maxLength={2048} disabled={disabled} onChange={(_, data) => setParent(data.value)} />
            </Field>
            {error && <p role="alert">{error}</p>}
          </>}
        </DialogContent>
        <DialogActions>
          <Button onClick={close}>キャンセル</Button>
          {review ? <>
            <Button onClick={() => { setReview(false); setConfirmed(false); }}>編集に戻る</Button>
            <Button appearance="primary" disabled={disabled || !confirmed || !!error}
              onClick={() => { if (confirmed && !disabled && !error) { close(); onSubmit(edit); } }}>確認して名前変更・移動</Button>
          </> : <Button appearance="primary" disabled={disabled || !!error}
            onClick={() => setReview(true)}>名前変更・移動の内容を確認</Button>}
        </DialogActions>
      </DialogBody>
    </DialogSurface>
  </Dialog>;
}
