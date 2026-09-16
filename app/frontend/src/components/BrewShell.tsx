import { ReactNode } from "react";
import { Badge, makeStyles, tokens } from "@fluentui/react-components";
import Logo from "./Logo";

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

export default function BrewShell({ children, approval = false }: { children: ReactNode; approval?: boolean }) {
  const s = useStyles();
  return (
    <div className={s.root}>
      <header className={s.header}>
        <Logo size={28} />
        <span className={s.brand}>MOUNTAIN / Brew</span>
        <Badge appearance="tint" color={approval ? "informative" : "success"}>
          {approval ? "承認担当者専用" : "ログイン不要"}
        </Badge>
        <nav className={s.links} aria-label="Brew ナビゲーション">
          <a href="/">{approval ? "MOUNTAIN" : "ログイン画面へ戻る"}</a>
          <a href={approval ? "/brew" : "/brew/approvals"}>
            {approval ? "申請画面" : "承認担当者はこちら"}
          </a>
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
