import { FormEvent, useEffect, useState } from "react";
import { useIsAuthenticated, useMsal } from "@azure/msal-react";
import {
  Badge, Button, Field, MessageBar, MessageBarBody, Spinner, Textarea,
  makeStyles, tokens,
} from "@fluentui/react-components";
import BrewShell from "../components/BrewShell";
import LoginPage from "./LoginPage";
import { getRuntimeConfig } from "../auth/runtimeConfig";
import {
  BrewApproval, brewDate, brewErrorMessage, brewRequest, brewStageLabels,
} from "../api/brew";

const useStyles = makeStyles({
  header: { display: "flex", gap: "12px", flexWrap: "wrap", alignItems: "center" },
  sub: { lineHeight: "1.8", color: tokens.colorNeutralForeground2 },
  list: { display: "flex", flexDirection: "column", gap: "18px", marginTop: "24px" },
  card: {
    display: "flex", flexDirection: "column", gap: "12px", padding: "24px",
    border: `1px solid ${tokens.colorNeutralStroke2}`, borderRadius: tokens.borderRadiusLarge,
    backgroundColor: tokens.colorNeutralBackground1, overflowWrap: "anywhere",
  },
  title: { fontSize: "18px", margin: 0 },
  details: { display: "grid", gridTemplateColumns: "auto 1fr", gap: "8px 16px", margin: 0 },
  value: { margin: 0 },
  form: { display: "flex", flexDirection: "column", gap: "12px" },
  actions: { display: "flex", gap: "12px", flexWrap: "wrap" },
});

export default function BrewApprovals() {
  const authenticated = useIsAuthenticated();
  if (!getRuntimeConfig().auth_enabled) {
    return <BrewShell mode="approval"><h1>Brew 承認</h1><p>承認には Entra ID の設定とサインインが必要です。IT 管理者に連絡してください。</p></BrewShell>;
  }
  if (!authenticated) return <LoginPage purpose="brewApproval" />;
  return <ApprovalsList />;
}

function ApprovalsList() {
  const s = useStyles();
  const { instance } = useMsal();
  const [items, setItems] = useState<BrewApproval[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    brewRequest<{ items: BrewApproval[] }>("/approvals", undefined, true, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setItems(data.items);
      })
      .catch((e: unknown) => {
        if (!controller.signal.aborted) {
          setItems([]);
          setError(brewErrorMessage(e));
        }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [refresh]);

  const signOut = async () => {
    try {
      await instance.logoutPopup();
    } catch {
      setError("サインアウトできませんでした。もう一度お試しください。");
    }
  };
  const account = instance.getActiveAccount() ?? instance.getAllAccounts()[0];

  return (
    <BrewShell mode="approval">
      <h1>Brew の申請・承認</h1>
      <p className={s.sub}>
        Brew 専用の承認グループで権限を確認します。MOUNTAIN の利用権限・管理者権限は使用しません。
        本人確認済みの申請を確認し、社内の本人確認手順に従って承認してください。
        自分自身の申請は承認できません。
        対応待ちを古い順に優先し、履歴を含めて最大 100 件表示します。
      </p>
      <div className={s.header}>
        <span>{account?.name || account?.username}</span>
        <Button onClick={() => void signOut()}>サインアウト</Button>
        <Button onClick={() => setRefresh((v) => v + 1)} disabled={loading}>一覧を更新</Button>
      </div>
      {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {loading ? <Spinner label="Brew の権限・申請を確認しています…" /> : (
        <div className={s.list}>
          {!error && !items.length && <p>申請はありません。</p>}
          {items.map((item) => <ApprovalCard key={item.request_id} item={item}
            onDecided={() => setRefresh((v) => v + 1)} />)}
        </div>
      )}
    </BrewShell>
  );
}

function ApprovalCard({ item, onDecided }: { item: BrewApproval; onDecided: () => void }) {
  const s = useStyles();
  const [reason, setReason] = useState("");
  const [decision, setDecision] = useState<"approve" | "reject" | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const decide = async (event: FormEvent) => {
    event.preventDefault();
    if (!decision || busy) return;
    setBusy(true);
    setError("");
    try {
      await brewRequest<BrewApproval>(`/approvals/${encodeURIComponent(item.request_id)}/decision`,
        { decision, reason: reason.trim() }, true);
      onDecided();
    } catch (e) {
      setError(brewErrorMessage(e));
      setDecision(null);
    } finally {
      setBusy(false);
    }
  };
  return (
    <article className={s.card}>
      <div className={s.header}>
        <h2 className={s.title}>{item.display_name}</h2>
        <Badge appearance="tint">{brewStageLabels[item.stage]}</Badge>
      </div>
      <dl className={s.details}>
        <dt>UPN</dt><dd className={s.value}>{item.upn}</dd>
        <dt>確認済み連絡先</dt><dd className={s.value}>{item.contact_label}</dd>
        <dt>申請日時</dt><dd className={s.value}>{brewDate(item.requested_at)}</dd>
        <dt>有効期限</dt><dd className={s.value}>{brewDate(item.expires_at)}</dd>
        <dt>申請番号</dt><dd className={s.value}>{item.request_id}</dd>
        {item.approver_name && <><dt>担当者</dt><dd className={s.value}>{item.approver_name}</dd></>}
        {item.decided_at && <><dt>判断日時</dt><dd className={s.value}>{brewDate(item.decided_at)}</dd></>}
        {item.reason && <><dt>理由・備考</dt><dd className={s.value}>{item.reason}</dd></>}
      </dl>
      {item.notification_warning && <MessageBar intent="warning"><MessageBarBody>{item.notification_warning}</MessageBarBody></MessageBar>}
      {item.stage === "failed" && <p className={s.sub}>重複発行を防ぐため、この申請は再承認できません。Entra の発行状況を確認してください。</p>}
      {error && <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {item.stage === "pending" && (
        <form className={s.form} onSubmit={(e) => void decide(e)}>
          <Field label="理由・備考（却下時は必須）" required={decision === "reject"}>
            <Textarea value={reason} maxLength={500} disabled={busy}
              required={decision === "reject"} onChange={(_, d) => setReason(d.value)} />
          </Field>
          {decision ? (
            <>
              <MessageBar intent="warning"><MessageBarBody>
                {decision === "approve" ? "このユーザーに一度だけ使える TAP を発行します。本人と申請内容を確認しましたか？" : "この申請を却下します。理由を確認してください。"}
              </MessageBarBody></MessageBar>
              <div className={s.actions}>
                <Button type="submit" appearance="primary" disabled={busy || (decision === "reject" && !reason.trim())}>
                  {busy ? "処理中…" : decision === "approve" ? "確認して TAP を発行" : "却下を確定"}
                </Button>
                <Button disabled={busy} onClick={() => setDecision(null)}>キャンセル</Button>
              </div>
            </>
          ) : (
            <div className={s.actions}>
              <Button appearance="primary" disabled={busy} onClick={() => setDecision("approve")}>承認</Button>
              <Button disabled={busy} onClick={() => setDecision("reject")}>却下</Button>
            </div>
          )}
        </form>
      )}
    </article>
  );
}
