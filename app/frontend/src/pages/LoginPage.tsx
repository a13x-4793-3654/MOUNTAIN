// Microsoft 365 サインイン画面（認証が有効な場合のみ表示）。
import { useState } from "react";
import {
  Button,
  Spinner,
  Text,
  makeStyles,
  tokens,
} from "@fluentui/react-components";
import { useMsal } from "@azure/msal-react";
import Logo from "../components/Logo";
import { loginRequest } from "../auth/msal";
import { isBrewEnrollmentEnabled } from "../auth/runtimeConfig";

const useStyles = makeStyles({
  root: {
    display: "flex",
    alignItems: "center",
    justifyContent: "center",
    height: "100vh",
    overflowY: "auto",
    padding: "20px",
    backgroundColor: tokens.colorNeutralBackground2,
  },
  card: {
    display: "flex",
    flexDirection: "column",
    alignItems: "center",
    rowGap: "16px",
    padding: "40px 48px",
    borderRadius: "12px",
    backgroundColor: tokens.colorNeutralBackground1,
    boxShadow: tokens.shadow16,
    width: "100%",
    maxWidth: "480px",
    margin: "auto",
  },
  brand: { fontWeight: 700, fontSize: "22px", letterSpacing: "0.5px" },
  sub: { color: tokens.colorNeutralForeground3, fontSize: "13px" },
  err: { color: tokens.colorPaletteRedForeground1, fontSize: "12px" },
});

export default function LoginPage({ purpose = "mountain", onSignedIn }: {
  purpose?: "mountain" | "brewApproval" | "brewEnrollment";
  onSignedIn?: () => void;
}) {
  const s = useStyles();
  const { instance } = useMsal();
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const signIn = async () => {
    setBusy(true);
    setErr(null);
    try {
      const result = await instance.loginPopup(loginRequest());
      if (result.account) instance.setActiveAccount(result.account);
      onSignedIn?.();
    } catch (e) {
      setErr("サインインに失敗しました。もう一度お試しください。");
      void e;
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={s.root}>
      <div className={s.card}>
        <Logo size={48} />
        <span className={s.brand}>MOUNTAIN</span>
        <Text as={purpose === "brewEnrollment" ? "h1" : "span"} className={s.sub}>{purpose === "brewApproval" ? "Brew 承認担当者のサインイン"
          : purpose === "brewEnrollment" ? "Brew 本人確認の事前準備にサインイン" : "債権・家計管理システム"}</Text>
        {purpose === "brewEnrollment" && <Text className={s.sub}>
          準備情報の確認のみです。KYC・Face Check・自動 TAP は利用できません。
          Brew 復旧対象のご自身の会社アカウントを使用してください。MOUNTAIN の業務権限や承認者権限は不要です。
        </Text>}
        {busy ? (
          <Spinner label="サインインしています…" />
        ) : (
          <Button appearance="primary" size="large" onClick={signIn}>
            Microsoft 365 でサインイン
          </Button>
        )}
        {err && <Text className={s.err} role="alert">{err}</Text>}
        <Text className={s.sub}>{purpose === "brewApproval" ? "Brew 承認グループのアカウントを使用してください" : "会社のアカウントでログインしてください"}</Text>
        <a href="/brew">パスワード再発行サポート（Brew）</a>
        <Text className={s.sub}>サインインできない方も利用できます</Text>
        {purpose !== "brewEnrollment" && isBrewEnrollmentEnabled() && <a href="/brew/enrollment">本人確認の事前準備</a>}
      </div>
    </div>
  );
}
