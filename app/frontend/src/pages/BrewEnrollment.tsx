import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import { InteractionStatus } from "@azure/msal-browser";
import { useIsAuthenticated, useMsal } from "@azure/msal-react";
import {
  Badge, Button, MessageBar, MessageBarBody, Spinner, makeStyles, tokens,
} from "@fluentui/react-components";
import BrewShell from "../components/BrewShell";
import LoginPage from "./LoginPage";
import { getRuntimeConfig, isBrewEnrollmentEnabled } from "../auth/runtimeConfig";
import { BrewApiError, BrewEnrollment as Enrollment, brewErrorMessage, brewRequest } from "../api/brew";

const useStyles = makeStyles({
  title: { fontSize: "28px", lineHeight: "1.4", margin: "8px 0 12px" },
  sub: { lineHeight: "1.8", color: tokens.colorNeutralForeground2 },
  actions: { display: "flex", flexWrap: "wrap", gap: "12px", marginBottom: "20px" },
  sections: { display: "flex", flexDirection: "column", gap: "20px" },
  card: {
    padding: "24px", border: `1px solid ${tokens.colorNeutralStroke2}`,
    borderRadius: tokens.borderRadiusLarge, backgroundColor: tokens.colorNeutralBackground1,
    overflowWrap: "anywhere", minWidth: 0,
  },
  heading: { fontSize: "20px", lineHeight: "1.5", margin: "0 0 16px" },
  details: {
    display: "grid", gridTemplateColumns: "120px minmax(0, 1fr)", gap: "12px 16px", margin: 0,
    "@media (max-width: 480px)": { gridTemplateColumns: "minmax(0, 1fr)", gap: "8px" },
  },
  value: { margin: 0 },
  list: { paddingLeft: "24px", lineHeight: "1.8", margin: 0 },
  item: { marginBottom: "16px" },
  requirement: { display: "flex", gap: "12px", alignItems: "center", flexWrap: "wrap" },
  operation: { paddingTop: "16px", borderTop: `1px solid ${tokens.colorNeutralStroke2}` },
});

const requirements: Record<Enrollment["requirements"][number]["code"], string> = {
  credential_specification: "Verified ID の発行元・写真項目・取り扱い",
  integration_contract: "購入済み契約での MOUNTAIN 独自連携の利用権",
  pricing: "本人確認・再利用・Face Check の料金条件",
};

// Fail closed if the service returns something other than this preparation-only contract.
function isPreparation(data: Enrollment): boolean {
  return data?.stage === "preparation" && data.provider === "1Kosmos"
    && [data.account?.oid, data.account?.upn, data.account?.name].every((value) => typeof value === "string" && !!value.trim())
    && data.credential_status === "unknown"
    && data.capabilities?.kyc_start === false && data.capabilities.face_check === false && data.capabilities.automatic_tap === false
    && Array.isArray(data.requirements) && data.requirements.length === 3
    && Object.keys(requirements).every((code) => data.requirements.some((item) => item?.code === code && item.status === "unconfirmed"));
}

export default function BrewEnrollment() {
  if (!isBrewEnrollmentEnabled()) {
    return (
      <BrewShell mode="enrollment">
        <h1>Brew 本人確認の事前準備</h1>
        <MessageBar intent="warning" role="status"><MessageBarBody>
          事前準備ポータルは現在無効です。
          {!getRuntimeConfig().auth_enabled && " 利用には Entra ID の認証設定が必要です。"}
          IT 管理者に連絡してください。準備情報の取得や本人確認の処理は行っていません。
        </MessageBarBody></MessageBar>
        <RecoveryAlternative />
      </BrewShell>
    );
  }
  return <EnrollmentAuthGate />;
}

function EnrollmentAuthGate() {
  const { instance, inProgress } = useMsal();
  const authenticated = useIsAuthenticated();
  const [signingOut, setSigningOut] = useState(false);
  const [signOutError, setSignOutError] = useState("");
  const [sessionVersion, setSessionVersion] = useState(0);
  const subscribe = useCallback((notify: () => void) => {
    const id = instance.addEventCallback(notify);
    return () => { if (id) instance.removeEventCallback(id); };
  }, [instance]);
  const getIdentity = useCallback(() => {
    const account = instance.getActiveAccount() ?? instance.getAllAccounts()[0];
    return account ? JSON.stringify([account.homeAccountId, account.localAccountId, account.tenantId]) : "";
  }, [instance]);
  // Active-account changes may not change MSAL's accounts array.
  const identity = useSyncExternalStore(subscribe, getIdentity);

  const signOut = async () => {
    setSigningOut(true);
    setSignOutError("");
    setSessionVersion((value) => value + 1);
    try {
      await instance.logoutPopup();
    } catch {
      setSignOutError("サインアウトできませんでした。もう一度お試しください。準備情報は改めて取得します。");
    } finally {
      setSigningOut(false);
    }
  };

  if (signingOut || inProgress === InteractionStatus.Logout) {
    return <BrewShell mode="enrollment"><Spinner label="サインアウトしています…" /></BrewShell>;
  }
  if (!authenticated || !identity) return <LoginPage purpose="brewEnrollment" />;
  return <EnrollmentPreparation key={`${identity}:${sessionVersion}`} onSignOut={() => void signOut()} signOutError={signOutError} />;
}

function EnrollmentPreparation({ onSignOut, signOutError }: { onSignOut: () => void; signOutError: string }) {
  const s = useStyles();
  const [data, setData] = useState<Enrollment | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setData(null);
    setLoading(true);
    setError("");
    brewRequest<Enrollment>("/enrollment", undefined, true, controller.signal)
      .then((response) => {
        if (controller.signal.aborted) return;
        if (!isPreparation(response)) {
          throw new BrewApiError("準備情報の形式を確認できませんでした。IT 管理者に連絡してください。", 502);
        }
        setData(response);
      })
      .catch((e: unknown) => {
        if (!controller.signal.aborted) setError(brewErrorMessage(e));
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [refresh]);

  const retry = () => {
    setData(null);
    setLoading(true);
    setError("");
    setRefresh((value) => value + 1);
  };

  return (
    <BrewShell mode="enrollment">
      <h1 className={s.title}>Brew 本人確認の事前準備</h1>
      <p className={s.sub}>
        フェーズ 1：情報確認のみ。1Kosmos を利用する初回登録・将来の復旧に向けた準備ページです。
        ご自身のアカウントと準備事項を確認できます。証明書の発行・本人確認・TAP 発行は行いません。
      </p>
      <p className={s.sub}>
        Brew の復旧対象グループで利用資格を確認します。MOUNTAIN の業務権限やユーザー登録とは独立しています。
        このページの利用によって承認者権限が付与されることはありません。
      </p>
      <p className={s.sub}>
        現在は Entra サインインが必要です。サインイン手段がない新規利用者向けの招待ウィザード、
        ビデオ通話による本人確認・初回登録の承認はまだ利用できません。
      </p>
      <div className={s.actions}>
        <Button onClick={retry} disabled={loading}>{error ? "再試行" : "準備情報を再読み込み"}</Button>
        <Button onClick={onSignOut}>サインアウト</Button>
      </div>
      {signOutError && <MessageBar intent="error" role="alert"><MessageBarBody>{signOutError}</MessageBarBody></MessageBar>}
      <div className={s.sections} aria-busy={loading}>
        {loading && <Spinner label="ご自身のアカウントと準備情報を確認しています…" />}
        {error && <MessageBar intent="error" role="alert"><MessageBarBody>
          <strong>準備情報を取得できませんでした。</strong> {error}
          <p>アカウント・証明書の状態は表示していません。再試行するか、IT 管理者に連絡してください。
            サインインのエラーが続く場合はサインアウトしてから再度サインインしてください。</p>
        </MessageBarBody></MessageBar>}
        {data && (
          <>
            <section className={s.card} aria-labelledby="enrollment-account">
              <h2 className={s.heading} id="enrollment-account">ご自身のアカウント</h2>
              <dl className={s.details}>
                <dt>表示名</dt><dd className={s.value}>{data.account.name}</dd>
                <dt>ユーザー名（UPN）</dt><dd className={s.value}>{data.account.upn}</dd>
                <dt>オブジェクト ID</dt><dd className={s.value}>{data.account.oid}</dd>
              </dl>
              <p className={s.sub}>サーバーが確認したサインイン中のアカウントです。この画面で編集することはできません。</p>
            </section>
            <section className={s.card} aria-labelledby="enrollment-credential">
              <h2 className={s.heading} id="enrollment-credential">証明書（Verified ID）の状態</h2>
              <Badge appearance="tint" color="informative">不明・確認不可</Badge>
              <p className={s.sub}>
                証明書の発行・保有状況を照会していません。{data.provider} への接続、身分証や写真のアップロード、
                本人確認の証跡記録は行いません。
              </p>
            </section>
            <section className={s.card} aria-labelledby="enrollment-requirements">
              <h2 className={s.heading} id="enrollment-requirements">利用開始前に確認が必要な事項</h2>
              <ul className={s.list}>
                {data.requirements.map((item) => <li key={item.code} className={s.item}>
                  <div className={s.requirement}><span>{requirements[item.code]}</span><Badge appearance="outline">未確認</Badge></div>
                </li>)}
              </ul>
              <p className={s.sub}>
                Microsoft Security Store のサブスクリプション有効化と、MOUNTAIN の接続完了は別です。
                この画面では契約の有効化状態を照会していません。「未確認」は独自連携の利用権・仕様・料金の確認事項で、
                サブスクリプションが未有効化という意味ではありません。
              </p>
            </section>
            <section className={s.card} aria-labelledby="enrollment-plan">
              <h2 className={s.heading} id="enrollment-plan">準備から将来の復旧まで</h2>
              <ol className={s.list}>
                <li className={s.item} aria-current="step">現在：このページでご自身のアカウントと準備事項を確認する。</li>
                <li className={s.item}>IT 管理者が証明書の仕様・連携契約・料金を確認し、別途実装と有効化の承認を得る。</li>
                <li className={s.item}>将来の初回登録（未提供）：作成済み Entra アカウントへの招待から 1Kosmos で本人確認し、
                  Verified ID を Authenticator に保存する。</li>
                <li className={s.item}>将来の初回承認（未提供）：Verified ID の提示・Face Check 後、
                  MOUNTAIN 内で管理者と連続60秒以上のビデオ本人確認を行い、管理者の承認後に TAP を発行する。
                  両者が参加し申請者の映像が有効な時間だけを数え、切断・退室・映像停止で0秒に戻す。
                  60秒経過だけでは自動承認しない。</li>
                <li>将来のルート A（未提供）：取得済みの Verified ID と Face Check による確認後、自動 TAP 発行につなぐ。</li>
              </ol>
            </section>
            <section className={s.card} aria-labelledby="enrollment-disabled">
              <h2 className={s.heading} id="enrollment-disabled">現在利用できない操作</h2>
              <div className={s.operation}>
                <Button disabled aria-describedby="kyc-disabled">KYC を開始</Button>
                <p id="kyc-disabled" className={s.sub}>準備段階のため開始できません。証明書の仕様・連携契約・料金が未確認です。</p>
              </div>
              <div className={s.operation}>
                <Button disabled aria-describedby="face-check-disabled">Face Check</Button>
                <p id="face-check-disabled" className={s.sub}>証明書を使った照合は未提供です。このページでは証明書や顔画像を送信しません。</p>
              </div>
              <div className={s.operation}>
                <Button disabled aria-describedby="automatic-tap-disabled">自動 TAP を発行</Button>
                <p id="automatic-tap-disabled" className={s.sub}>ルート A は未提供です。自動発行の処理は行いません。既存の担当者承認による復旧をご利用ください。</p>
              </div>
            </section>
          </>
        )}
      </div>
      <RecoveryAlternative />
    </BrewShell>
  );
}

function RecoveryAlternative() {
  const s = useStyles();
  return (
    <section className={s.sub} aria-labelledby="enrollment-recovery">
      <h2 id="enrollment-recovery" className={s.heading}>既存の復旧手順（ルート B）</h2>
      <p>登録済みの電話またはメールのどちらかで確認コード（OTP）を受け取り、担当者の承認後に TAP を受け取る手順は引き続き利用できます。
        この事前準備はルート B の利用条件ではありません。</p>
      <p>ユーザー名（UPN）と同じメールアドレスは確認コードの送信先に使用できません。</p>
      <a href="/brew">電話・メールと担当者承認で復旧する</a>
    </section>
  );
}
