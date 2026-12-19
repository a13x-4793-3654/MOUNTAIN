import { useEffect, useRef, useState } from "react";
import { Button, Checkbox, Field, Input, MessageBar, MessageBarBody } from "@fluentui/react-components";
import {
  CloudRecoveryConfig, CloudRecoveryResult, getCloudRecovery, getCloudRecoveryConfig,
  RecoveryKind, revealCloudRecovery, startCloudRecovery,
} from "../../api/cloudRecovery";
import type { UserDetail } from "../../api/directory";
import { useAuth } from "../../auth/AuthContext";
import { useDirectoryStyles } from "./DirectoryStyles";

export function CloudRecoveryActions({ user, disabled, onModeChange }: {
  user: UserDetail; disabled: boolean; onModeChange: (enabled: boolean | null) => void;
}) {
  const s = useDirectoryStyles();
  const { me } = useAuth();
  const [config, setConfig] = useState<CloudRecoveryConfig | null>(null);
  const [operation, setOperation] = useState<CloudRecoveryResult | null>(null);
  const [id, setId] = useState("");
  const [resumeId, setResumeId] = useState("");
  const [kind, setKind] = useState<RecoveryKind | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [revealConfirmed, setRevealConfirmed] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [secret, setSecret] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;

  useEffect(() => {
    const active = ++generation.current;
    onModeChange(null);
    setConfig(null); setOperation(null); setId(""); setResumeId(""); setKind(null); setConfirmed(false);
    setRevealConfirmed(false); setAttempted(false); setSecret(""); setError(""); setBusy(false);
    void getCloudRecoveryConfig().then((value) => {
      if (generation.current !== active) return;
      setConfig(value); onModeChange(value.enabled);
    }).catch((cause: unknown) => {
      if (generation.current === active) setError(cause instanceof Error ? cause.message : "復旧機能の構成を確認できません。");
    });
    return () => { generation.current++; };
  }, [user.id, me?.id, onModeChange]);
  useEffect(() => { if (disabled) setSecret(""); }, [disabled]);
  useEffect(() => {
    if (!secret || !operation) return;
    const remaining = Date.parse(operation.expires_at) - Date.now();
    if (remaining <= 0) { setSecret(""); return; }
    const timer = window.setTimeout(() => setSecret(""), remaining);
    return () => window.clearTimeout(timer);
  }, [secret, operation?.expires_at]);

  async function check(operationId = id) {
    if (!operationId || disabled || busy) return;
    const active = generation.current;
    setBusy(true); setError("");
    try {
      const value = await getCloudRecovery(operationId);
      if (value.operation_id !== operationId || value.user_id !== user.id) throw new Error("対象の復旧結果を確認できません。");
      if (generation.current === active) setOperation(value);
    } catch (cause) {
      if (generation.current === active) setError(cause instanceof Error ? cause.message : "元の操作の結果を確認できません。再発行は行いません。");
    } finally {
      if (generation.current === active) setBusy(false);
    }
  }
  useEffect(() => {
    if (operation?.state !== "pending" || disabled || error || busy) return;
    const timer = window.setTimeout(() => { void check(); }, 5000);
    return () => window.clearTimeout(timer);
  }, [operation, disabled, error, busy, id]);

  if (!config && !error) return <p role="status">復旧機能の構成を確認中…</p>;
  if (config?.enabled === false) return null;
  return <section className={s.card}>
    <h3>Entra 起点の復旧・TAP</h3>
    <MessageBar intent="warning"><MessageBarBody>
      パスワード再設定は Entra から AD への書き戻しと次回サインイン時の変更要求を使います。
      受付は完了ではありません。TAP はパスワード同期を待たずに利用できますが、AD パスワードを変更するものではありません。
      新しい TAP は既存 TAP を置き換えます。
    </MessageBarBody></MessageBar>
    {!id && <div className={s.row}>
      <Button disabled={disabled || !config?.password_enabled} onClick={() => { setKind("password"); setConfirmed(false); }}>Entra / AD パスワードをリセット</Button>
      <Button disabled={disabled || !config} onClick={() => { setKind("tap"); setConfirmed(false); }}>TAP を発行</Button>
    </div>}
    {!id && <div className={s.row}>
      <Field label="既存の操作 ID">
        <Input value={resumeId} maxLength={36} autoComplete="off" disabled={disabled || busy || !config}
          onChange={(_, value) => setResumeId(value.value)} />
      </Field>
      <Button disabled={disabled || busy || !config || !resumeId.trim()} onClick={() => {
        const previousId = resumeId.trim().toLowerCase();
        setId(previousId); setKind(null);
        void check(previousId);
      }}>再送せず既存の操作を確認</Button>
    </div>}
    {config && !config.password_enabled && <p>パスワード再設定には、AD 書き戻し・対象ユーザーのライセンスの確認と有効化が必要です。TAP 発行は別に利用できます。</p>}
    {kind && !id && <>
      <p>対象: {user.account_name} / {user.id}。{kind === "tap" ? `${config?.tap_minutes} 分・一回利用の TAP を発行します。` : "MOUNTAIN がランダムなパスワードを生成します。AD のみの再設定への切り替えは行いません。"}</p>
      <Checkbox label="権限者として本人・対象・安全な受け渡し方法を確認しました" checked={confirmed}
        disabled={disabled || busy} onChange={(_, value) => setConfirmed(value.checked === true)} />
      <Button appearance="primary" disabled={disabled || busy || !confirmed || !config}
        onClick={() => {
          if (!confirmed || !kind || disabled || busy) return;
          const active = generation.current;
          const nextId = crypto.randomUUID();
          setId(nextId); setBusy(true); setError(""); setConfirmed(false);
          void startCloudRecovery(user, kind, nextId).then((value) => {
            if (value.operation_id !== nextId || value.user_id !== user.id || value.kind !== kind) throw new Error("対象の復旧応答を確認できません。");
            if (generation.current === active) setOperation(value);
          }).catch((cause: unknown) => {
            if (generation.current === active) setError(cause instanceof Error ? cause.message : "送信結果が不明です。元の操作 ID で確認し、再発行しないでください。");
          }).finally(() => { if (generation.current === active) setBusy(false); });
        }}>確認して{kind === "tap" ? "TAP を発行" : "パスワードを再設定"}</Button>
    </>}
    {id && <p>操作 ID: {id}（画面を閉じる前に控えてください）</p>}
    {operation && <p role="status">{operation.message}</p>}
    {id && <Button disabled={disabled || busy} onClick={() => { void check(); }}>元の操作の結果を確認</Button>}
    {operation?.reveal_available && !attempted && <>
      <p>表示期限: {new Date(operation.expires_at).toLocaleString("ja-JP")}</p>
      <Checkbox label="一回限りの表示を了承し、安全に本人へ受け渡します" checked={revealConfirmed}
        disabled={disabled || busy} onChange={(_, value) => setRevealConfirmed(value.checked === true)} />
      <Button disabled={disabled || busy || !revealConfirmed} onClick={() => {
        if (!revealConfirmed || !operation || attempted || disabled) return;
        const active = generation.current;
        setAttempted(true); setBusy(true); setError("");
        void revealCloudRecovery(id).then((value) => {
          if (value.operation_id !== id || value.kind !== operation.kind) throw new Error("復旧用の生成値を確認できません。");
          if (generation.current === active && !disabledRef.current) setSecret(value.value);
        }).catch((cause: unknown) => {
          if (generation.current === active) setError(cause instanceof Error ? cause.message : "一回限りの表示を取得できませんでした。再取得は行いません。");
        }).finally(() => { if (generation.current === active) setBusy(false); });
      }}>生成値を一度だけ表示</Button>
    </>}
    {secret && <>
      <Field label={operation?.kind === "tap" ? "Temporary Access Pass" : "一時パスワード"}>
        <Input readOnly autoComplete="off" value={secret} />
      </Field>
      <Button onClick={() => setSecret("")}>閉じて消去</Button>
    </>}
    {attempted && !secret && <p>一回限りの表示を要求済みです。通信途絶でも再取得しません。</p>}
    {error && <p role="alert">{error}</p>}
    {busy && <p role="status">復旧処理を確認中…</p>}
  </section>;
}
