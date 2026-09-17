import { ReactNode, useEffect, useState } from "react";
import { Badge, makeStyles, tokens } from "@fluentui/react-components";
import Logo from "./Logo";
import { isBrewEnrollmentEnabled, loadRuntimeConfig } from "../auth/runtimeConfig";

const useStyles = makeStyles({
  root: {
    height: "100vh",
    overflowY: "auto",
    backgroundColor: tokens.colorNeutralBackground2,
    color: tokens.colorNeutralForeground1,
  },
  header: {
    display: "flex",
    alignItems: "center",
    flexWrap: "wrap",
    gap: "12px",
    padding: "20px 24px",
    backgroundColor: tokens.colorNeutralBackground1,
    borderBottom: `1px solid ${tokens.colorNeutralStroke2}`,
  },
  brand: { fontSize: "16px", fontWeight: 700, letterSpacing: "1px" },
  links: { marginLeft: "auto", display: "flex", gap: "20px", flexWrap: "wrap" },
  main: { maxWidth: "820px", margin: "0 auto", padding: "32px 20px 48px" },
  footer: { marginTop: "28px", lineHeight: "1.8", color: tokens.colorNeutralForeground2 },
});

export default function BrewShell({ children, mode = "recovery" }: {
  children: ReactNode;
  mode?: "recovery" | "approval" | "enrollment";
}) {
  const s = useStyles();
  const [enrollmentEnabled, setEnrollmentEnabled] = useState(isBrewEnrollmentEnabled);
  useEffect(() => {
    if (mode !== "recovery") return;
    let mounted = true;
    // Discover optional navigation without delaying or authenticating public recovery.
    void loadRuntimeConfig().then((config) => {
      if (mounted) setEnrollmentEnabled(isBrewEnrollmentEnabled(config));
    });
    return () => { mounted = false; };
  }, [mode]);
  return (
    <div className={s.root}>
      <header className={s.header}>
        <Logo size={28} />
        <span className={s.brand}>MOUNTAIN / Brew</span>
        <Badge appearance="tint" color={mode === "recovery" ? "success" : "informative"}>
          {mode === "approval" ? "承認担当者専用" : mode === "enrollment" ? "準備のみ・要サインイン" : "ログイン不要"}
        </Badge>
        <nav className={s.links} aria-label="Brew ナビゲーション">
          <a href="/">{mode === "recovery" ? "ログイン画面へ戻る" : "MOUNTAIN"}</a>
          <a href={mode === "recovery" ? "/brew/approvals" : "/brew"}>
            {mode === "recovery" ? "承認担当者はこちら" : "申請画面"}
          </a>
          {enrollmentEnabled && mode !== "enrollment" && <a href="/brew/enrollment">本人確認の事前準備</a>}
        </nav>
      </header>
      <main className={s.main}>
        {children}
        <footer className={s.footer}>
          Brew は MOUNTAIN の業務画面とは独立したサインイン復旧サポートです。
          MOUNTAIN の利用権限は必要ありません。
          登録済みの連絡先を利用できない場合や身に覚えのない申請がある場合は、
          社内の IT 管理者に連絡してください。
        </footer>
      </main>
    </div>
  );
}
