import { FormEvent, useEffect, useRef, useState } from "react";
import {
  Badge, Button, Field, Input, MessageBar, MessageBarBody,
  Radio, RadioGroup, Spinner, makeStyles, tokens,
} from "@fluentui/react-components";
import BrewShell from "../components/BrewShell";
import {
  BrewLinked, BrewSession, brewDate, brewErrorMessage, brewRequest, brewStageLabels,
} from "../api/brew";
import { loadRuntimeConfig } from "../auth/runtimeConfig";
import { initMsal } from "../auth/msal";

const useStyles = makeStyles({
  title: { fontSize: "28px", lineHeight: "1.4", margin: "8px 0 12px" },
  lead: { lineHeight: "1.9", color: tokens.colorNeutralForeground2 },
  steps: {
    display: "flex", flexWrap: "wrap", gap: "12px 28px",
    padding: "20px 0 20px 24px", color: tokens.colorNeutralForeground2,
  },
  active: { color: tokens.colorBrandForeground1, fontWeight: 700 },
  card: {
    display: "flex", flexDirection: "column", gap: "20px",
    padding: "28px", backgroundColor: tokens.colorNeutralBackground1,
    border: `1px solid ${tokens.colorNeutralStroke2}`, borderRadius: tokens.borderRadiusLarge,
    boxShadow: tokens.shadow4, minWidth: 0,
  },
  form: { display: "flex", flexDirection: "column", gap: "18px" },
  names: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: "16px" },
  actions: { display: "flex", flexWrap: "wrap", gap: "12px" },
  sub: { color: tokens.colorNeutralForeground2, lineHeight: "1.8", margin: 0 },
  heading: { margin: 0, fontSize: "20px", lineHeight: "1.5" },
  code: { fontSize: "24px", fontFamily: "monospace", letterSpacing: "2px", width: "100%" },
  qr: { width: "220px", height: "220px", alignSelf: "flex-start" },
  meta: { fontSize: "12px", overflowWrap: "anywhere", color: tokens.colorNeutralForeground2 },
});

const steps = ["本人情報", "連絡先", "確認コード", "承認・受け取り"];

export default function BrewSupport() {
  const s = useStyles();
  const [session, setSession] = useState<BrewSession | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [upn, setUpn] = useState("");
  const [surname, setSurname] = useState("");
  const [givenName, setGivenName] = useState("");
  const [contactId, setContactId] = useState("");
  const [code, setCode] = useState("");
  const [copied, setCopied] = useState(false);
  const [now, setNow] = useState(Date.now());
  const [refresh, setRefresh] = useState(0);
  const mounted = useRef(true);
  const acting = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const state = await brewRequest<BrewSession>("/session", undefined, false, controller.signal);
        if (controller.signal.aborted) return;
        setSession(state);
        setError("");
        if (linkedActive(state.linked)) {
          timer = setTimeout(() => void poll(), 3000);
        } else if (state.stage === "pending" || state.stage === "issuing") {
          timer = setTimeout(() => void poll(), 10000);
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(brewErrorMessage(e));
      }
    };
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [refresh]);

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  // Prepare sign-in in advance so the popup opens directly from the click (popup blockers).
  const linkedStartable = !!session?.linked && ["available", "failed", "expired"].includes(session.linked.status);
  useEffect(() => {
    if (!linkedStartable) return;
    void loadRuntimeConfig()
      .then((config) => (config.auth_enabled ? initMsal() : undefined))
      .catch(() => undefined);
  }, [linkedStartable]);

  const update = async (path: string, body: unknown, bearer?: string) => {
    if (acting.current) return;
    acting.current = true;
    setBusy(true);
    setError("");
    setCopied(false);
    try {
      const next = await brewRequest<BrewSession>(path, body, false, undefined, bearer);
      if (!mounted.current) return;
      setSession(next);
      setCode("");
      if (next.stage === "start") {
        setContactId("");
        setUpn("");
        setSurname("");
        setGivenName("");
      }
      if (next.stage === "pending" || next.stage === "issuing" || linkedActive(next.linked)) setRefresh((v) => v + 1);
    } catch (e) {
      if (!mounted.current) return;
      const message = brewErrorMessage(e);
      // Recover the durable state after a timeout or a lockout without repeating a write.
      try {
        const next = await brewRequest<BrewSession>("/session");
        if (mounted.current) {
          setSession(next);
          if (next.stage === "pending" || next.stage === "issuing" || linkedActive(next.linked)) {
            setRefresh((v) => v + 1);
          }
        }
      } catch {
        if (mounted.current) setSession(null);
      }
      if (mounted.current) setError(message);
    } finally {
      acting.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const submitIdentity = (event: FormEvent) => {
    event.preventDefault();
    if (!givenName.trim() && !surname.trim()) {
      setError("姓または名を入力してください。");
      return;
    }
    void update("/start", { upn: upn.trim(), given_name: givenName.trim(), surname: surname.trim() });
  };

  // Route C: a fresh sign-in by the linked identity account, used for this one request only.
  const linkedSignIn = async () => {
    if (acting.current) return;
    setError("");
    let token = "";
    try {
      const config = await loadRuntimeConfig();
      if (!config.auth_enabled || !config.entra.api_scope) throw new Error("sign-in unavailable");
      const msal = await initMsal();
      const result = await msal.loginPopup({ scopes: [config.entra.api_scope], prompt: "login" });
      token = result.accessToken;
      // Do not leave the identity account signed in to MOUNTAIN in this browser.
      await msal.clearCache({ account: result.account }).catch(() => undefined);
    } catch {
      token = "";
    }
    if (!mounted.current) return;
    if (!token) {
      setError("本人確認用アカウントでサインインできませんでした。もう一度お試しください。");
      return;
    }
    await update("/linked", {}, token);
  };
  const stage = session?.stage;
  const step = stage === "start" ? 0 : stage === "contact" ? 1 : stage === "verify" ? 2 : 3;
  const selected = session?.contacts?.find((contact) => contact.id === contactId)?.id
    || session?.contacts?.find((contact) => contact.label === session.contact_label)?.id
    || session?.contacts?.[0]?.id
    || "";
  const tapExpired = !!session?.tap_expires_at && now >= Date.parse(session.tap_expires_at);
  const otpExpired = !!session?.otp_expires_at && now >= Date.parse(session.otp_expires_at);
  const sessionExpired = !!session?.expires_at && now >= Date.parse(session.expires_at);
  const tap = stage === "approved" && !tapExpired && !sessionExpired ? session?.tap : undefined;

  useEffect(() => {
    if (tapExpired || sessionExpired) {
      setSession((current) => current?.tap ? { ...current, tap: undefined } : current);
    }
  }, [tapExpired, sessionExpired]);

  const copyTap = async () => {
    if (!tap) return;
    try {
      await navigator.clipboard.writeText(tap);
      setCopied(true);
      setError("");
    } catch {
      setError("コピーできませんでした。表示されている TAP を選択してコピーしてください。");
    }
  };

  return (
    <BrewShell>
      <h1 className={s.title}>パスワード再発行サポート</h1>
      <p className={s.lead}>
        サインインできないときに、本人確認を経て、一度だけ使える一時アクセスパス（TAP）を発行します。
        本人確認は、登録済みの連絡先と担当者の承認、または紐づく本人確認用アカウントと Verified ID で行います。
        通常のパスワードを直接変更する機能ではありません。
      </p>
      <ol className={s.steps} aria-label="復旧の手順">
        {steps.map((label, i) => (
          <li key={label} className={i === step ? s.active : undefined}
            aria-current={session && i === step ? "step" : undefined}>{label}</li>
        ))}
      </ol>
      <section className={s.card} aria-label="Brew 申請" aria-busy={busy}>
        {error && (
          <MessageBar intent="error" role="alert">
            <MessageBarBody>{error}</MessageBarBody>
          </MessageBar>
        )}
        {session?.notification_warning && (
          <MessageBar intent="warning"><MessageBarBody>{session.notification_warning}</MessageBarBody></MessageBar>
        )}
        {(session?.stage === "contact" || session?.stage === "verify") && session.reason && session.reason !== error && (
          <MessageBar intent="error" role="alert"><MessageBarBody>{session.reason}</MessageBarBody></MessageBar>
        )}
        {!session && !error && <Spinner label="申請状況を確認しています…" />}
        {!session && error && (
          <Button onClick={() => setRefresh((v) => v + 1)}>再読み込み</Button>
        )}
        {stage === "start" && (
          <form className={s.form} onSubmit={submitIdentity}>
            <h2 className={s.heading}>アカウントを確認</h2>
            <p className={s.sub}>会社のアカウントに登録されている情報を入力してください。</p>
            <Field label="ユーザー名（UPN）" required>
              <Input type="email" autoComplete="username" value={upn} maxLength={254}
                placeholder="name@example.com" required disabled={busy}
                onChange={(_, d) => setUpn(d.value)} />
            </Field>
            <div className={s.names}>
              <Field label="姓">
                <Input autoComplete="family-name" value={surname} maxLength={100}
                  aria-describedby="brew-name-hint" disabled={busy} onChange={(_, d) => setSurname(d.value)} />
              </Field>
              <Field label="名">
                <Input autoComplete="given-name" value={givenName} maxLength={100}
                  aria-describedby="brew-name-hint" disabled={busy} onChange={(_, d) => setGivenName(d.value)} />
              </Field>
            </div>
            <p id="brew-name-hint" className={s.sub}>
              アカウントに姓または名が登録されていない場合は、その欄を空欄のままにしてください。
            </p>
            <Button appearance="primary" type="submit" disabled={busy}>登録済みの連絡先を確認</Button>
          </form>
        )}
        {session && (stage === "contact" || stage === "verify") && session.linked && (
          <LinkedVerification linked={session.linked} busy={busy} now={now}
            hasContacts={!!session.contacts?.length} onSignIn={() => void linkedSignIn()} />
        )}
        {session && stage === "contact" && (!session.linked || !!session.contacts?.length) && (
          <form className={s.form} onSubmit={(e) => { e.preventDefault(); void update("/send-code", { contact_id: selected }); }}>
            <h2 className={s.heading}>確認コードの送信先</h2>
            <p className={s.sub}>
              利用できる連絡先を選択してください。登録済みの宛先にのみ送信できます。
              ユーザー名（UPN）と同じメールアドレスは表示されません。
              電話を選ぶと音声通話で確認コードをお知らせします。
            </p>
            <RadioGroup aria-label="登録済みの連絡先" value={selected}
              onChange={(_, d) => setContactId(d.value)} disabled={busy}>
              {session.contacts?.map((contact) => (
                <Radio key={contact.id} value={contact.id}
                  label={`${contact.kind === "phone" ? "電話" : "メール"}：${contact.label}`} />
              ))}
            </RadioGroup>
            {!session.contacts?.length && <p>利用できる連絡先がありません。IT 管理者に連絡してください。</p>}
            <Button appearance="primary" type="submit" disabled={busy || !selected}>確認コードを送信</Button>
          </form>
        )}
        {session && stage === "verify" && (
          <form className={s.form} onSubmit={(e) => { e.preventDefault(); void update("/verify", { code }); }}>
            <h2 className={s.heading}>確認コードを入力</h2>
            <p className={s.sub}>
              {session.reason ? `送信先：${session.contact_label}` : `${session.contact_label} に確認コードを送信しました。`}
            </p>
            <p className={s.sub}>有効期限：{brewDate(session.otp_expires_at)}</p>
            {otpExpired && <MessageBar intent="warning"><MessageBarBody>確認コードの有効期限が切れました。再送信してください。</MessageBarBody></MessageBar>}
            <Field label="6 桁の確認コード" required hint="5 回間違えると申請がロックされます。Entra アカウントは停止されません。">
              <Input value={code} autoComplete="one-time-code" inputMode="numeric"
                pattern="[0-9]{6}" minLength={6} maxLength={6} required disabled={busy || otpExpired}
                onChange={(_, d) => setCode(d.value)} />
            </Field>
            <Button appearance="primary" type="submit" disabled={busy || otpExpired || !/^\d{6}$/.test(code)}>
              本人確認を完了し、承認を申請
            </Button>
            <p className={s.sub}>再送信は 60 秒以上あけてください。新しいコードを送ると古いコードは使えなくなります。</p>
            <RadioGroup aria-label="再送信先" value={selected}
              onChange={(_, d) => setContactId(d.value)} disabled={busy}>
              {session.contacts?.map((contact) => (
                <Radio key={contact.id} value={contact.id} label={contact.label} />
              ))}
            </RadioGroup>
            <Button disabled={busy || !selected} onClick={() => void update("/send-code", { contact_id: selected })}>
              確認コードを再送信
            </Button>
          </form>
        )}
        {session && (stage === "pending" || stage === "issuing") && (
          <>
            <h2 className={s.heading}>{brewStageLabels[stage]}</h2>
            <Spinner label={stage === "pending" ? "担当者の承認をお待ちください" : "TAP を発行しています"} />
            <p className={s.sub}>
              このブラウザで申請状況を確認できます。10 秒ごとに更新します。
              Cookie を削除したり、別のブラウザに切り替えたりしないでください。
            </p>
            <p className={s.sub}>申請の有効期限：{brewDate(session.expires_at)}</p>
            <Button disabled={busy} onClick={() => setRefresh((v) => v + 1)}>申請状況を更新</Button>
          </>
        )}
        {session && stage === "approved" && (
          <>
            <h2 className={s.heading}>一時アクセスパス（TAP）</h2>
            {tap ? (
              <>
                <Badge appearance="tint" color="success">1 回限り有効</Badge>
                <Field label="あなたの TAP">
                  <Input className={s.code} value={tap} readOnly autoComplete="off" spellCheck={false} />
                </Field>
                <p className={s.sub}>有効期限：{brewDate(session.tap_expires_at)}</p>
                <div className={s.actions}>
                  <Button appearance="primary" onClick={() => void copyTap()}>{copied ? "コピーしました" : "TAP をコピー"}</Button>
                </div>
                <p className={s.sub}>
                  Microsoft のサインイン画面で「サインイン オプション」から一時アクセスパスを選び、
                  TAP を入力してください。復旧後は認証方法を確認・再登録してください。
                  TAP は他人に共有しないでください。
                </p>
                <a href="https://mysignins.microsoft.com/security-info" target="_blank" rel="noopener noreferrer">
                  Microsoft のセキュリティ情報を開く
                </a>
              </>
            ) : (
              <MessageBar intent="warning"><MessageBarBody>
                TAP の有効期限が切れたか、受け取れる状態ではありません。必要な場合は IT 管理者に連絡してください。
              </MessageBarBody></MessageBar>
            )}
          </>
        )}
        {session && stage && ["rejected", "expired", "locked", "failed"].includes(stage) && (
          <>
            <h2 className={s.heading}>{brewStageLabels[stage]}</h2>
            <p className={s.sub}>{session.reason || (
              stage === "locked" ? "確認コードの誤入力上限に達しました。時間をおいてやり直すか、IT 管理者に連絡してください。" :
              stage === "failed" ? "発行結果の確認が必要です。再発行せず、申請番号を IT 管理者にお伝えください。" :
              stage === "expired" ? "申請の有効期限が切れました。最初から申請してください。" :
              "申請は承認されませんでした。IT 管理者に確認してください。"
            )}</p>
          </>
        )}
        {session?.request_id && <p className={s.meta}>申請番号：{session.request_id}</p>}
        {busy && <Spinner size="small" label="処理中…" />}
        {stage && stage !== "start" && stage !== "pending" && stage !== "issuing" && stage !== "failed" && (
          <Button appearance="subtle" disabled={busy} onClick={() => void update("/reset", {})}>
            {stage === "approved" ? "表示を終了する" : "最初の画面に戻る"}
          </Button>
        )}
      </section>
    </BrewShell>
  );
}

function linkedActive(linked?: BrewLinked): boolean {
  return linked?.status === "presenting" || linked?.status === "retrieved";
}

function LinkedVerification({ linked, busy, now, hasContacts, onSignIn }: {
  linked: BrewLinked; busy: boolean; now: number; hasContacts: boolean; onSignIn: () => void;
}) {
  const s = useStyles();
  const qr = linked.qr_code?.startsWith("data:image/png;base64,") ? linked.qr_code : undefined;
  const deepLink = linked.url?.startsWith("openid-vc://") ? linked.url : undefined;
  const qrExpired = !!linked.expires_at && now >= Date.parse(linked.expires_at);
  const canStart = ["available", "failed", "expired"].includes(linked.status) && linked.attempts_left > 0;
  const provider = linked.provider?.trim() || "本人確認事業者";
  return (
    <section className={s.form} aria-labelledby="brew-linked-heading">
      <h2 id="brew-linked-heading" className={s.heading}>本人確認用アカウントで確認</h2>
      <p className={s.sub}>
        このアカウントに紐づく本人確認用アカウントでサインインし、Microsoft Authenticator の
        Verified ID（{provider}）と Face Check で本人確認します。確認できると、担当者の承認を待たずに TAP を発行します。
      </p>
      {canStart && (
        <>
          <p className={s.sub}>
            本人確認用アカウントにサインインできない場合は、先に Microsoft のサインイン画面で
            「その他のサインイン方法」から「アカウントを回復する」を選び、そのアカウントを回復してください。
          </p>
          {linked.status === "expired" && (
            <MessageBar intent="warning"><MessageBarBody>
              QR コードの有効期限が切れました。もう一度サインインしてください。
            </MessageBarBody></MessageBar>
          )}
          <Button appearance="primary" disabled={busy} onClick={onSignIn}>
            {linked.status === "available" ? "本人確認用アカウントでサインイン" : "もう一度サインインして確認"}
          </Button>
          {linked.status !== "available" && <p className={s.sub}>残りの確認回数：{linked.attempts_left} 回</p>}
        </>
      )}
      {linkedActive(linked) && (linked.status === "retrieved" ? (
        <Spinner label="Authenticator で確認しています…" />
      ) : qr ? (
        <>
          <p className={s.sub}>
            スマートフォンの Microsoft Authenticator で QR コードを読み取り、
            {provider} の Verified ID を提示して Face Check を行ってください。
          </p>
          <img className={s.qr} src={qr} alt="Verified ID を提示するための QR コード" />
          {deepLink && <a href={deepLink}>このスマートフォンの Authenticator で開く</a>}
          <p className={s.sub}>QR コードの有効期限：{brewDate(linked.expires_at)}</p>
          {qrExpired && <p className={s.sub}>有効期限を過ぎました。状態を更新しています…</p>}
        </>
      ) : (
        <Spinner label="Verified ID の確認を準備しています…" />
      ))}
      {linked.status === "exhausted" && (
        <MessageBar intent="warning"><MessageBarBody>
          この申請では、本人確認用アカウントでの確認回数の上限に達しました。
          {hasContacts ? "登録済みの連絡先による確認をご利用ください。" : "IT 管理者に連絡してください。"}
        </MessageBarBody></MessageBar>
      )}
      {hasContacts && (
        <p className={s.sub}>または、登録済みの連絡先に確認コードを送信し、担当者の承認を受けて TAP を受け取ることもできます。</p>
      )}
    </section>
  );
}
