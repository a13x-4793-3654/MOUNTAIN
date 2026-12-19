import { useCallback, useEffect, useState } from "react";
import {
  Button, MessageBar, MessageBarBody, Spinner, Tab, TabList, Text, makeStyles,
} from "@fluentui/react-components";
import { ArrowClockwise20Regular } from "@fluentui/react-icons";
import { JitOverview, fetchJitOverview } from "../api/jit";
import { isJitEnabled } from "../auth/runtimeConfig";
import ApprovalsTab from "../components/jit/ApprovalsTab";
import AuditTab from "../components/jit/AuditTab";
import DefinitionsTab from "../components/jit/DefinitionsTab";
import MonitorTab from "../components/jit/MonitorTab";
import RequestTab from "../components/jit/RequestTab";
import { errorText } from "../components/jit/shared";

const useStyles = makeStyles({
  root: { display: "grid", rowGap: "14px", minWidth: 0 },
  header: { display: "flex", alignItems: "center", flexWrap: "wrap", gap: "12px" },
});

type TabKey = "request" | "approvals" | "definitions" | "monitor" | "audit";

export default function Jit() {
  const s = useStyles();
  const [data, setData] = useState<JitOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [tab, setTab] = useState<TabKey>("request");
  const [now, setNow] = useState(Date.now());

  const reload = useCallback(async () => {
    try {
      setData(await fetchJitOverview());
      setError(null);
    } catch (e) {
      setError(errorText(e));
    }
  }, []);

  useEffect(() => {
    if (!isJitEnabled()) return;
    void reload();
    const timer = window.setInterval(() => { setNow(Date.now()); void reload(); }, 30_000);
    return () => window.clearInterval(timer);
  }, [reload]);

  if (!isJitEnabled()) {
    return <MessageBar intent="info"><MessageBarBody>特権ロールの一時付与 (JIT) は無効です。</MessageBarBody></MessageBar>;
  }
  if (!data && !error) return <Spinner label="読み込み中…" />;

  const notify = (text: string) => { setMessage(text); setNow(Date.now()); };

  return (
    <div className={s.root}>
      <div className={s.header}>
        <Text as="h1" size={600} weight="semibold">特権ロール (JIT)</Text>
        <Button size="small" icon={<ArrowClockwise20Regular />} onClick={() => { setNow(Date.now()); void reload(); }}>
          更新
        </Button>
      </div>
      <Text>
        グローバル管理者などの管理者ロールを、承認を得て必要な時間だけ付与します。申請・承認・定義の変更にはパスキーでの再認証が必要です。
      </Text>
      {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {message && (
        <MessageBar intent="success"><MessageBarBody>{message}</MessageBarBody></MessageBar>
      )}
      {data && !data.worker.healthy && (
        <MessageBar intent="warning">
          <MessageBarBody>付与ワーカーが応答していません。承認しても付与・終了が遅れる可能性があります。</MessageBarBody>
        </MessageBar>
      )}
      {data && data.worker.policy_ok === false && (
        <MessageBar intent="error">
          <MessageBarBody>再認証の条件付きアクセスを確認できないため、新しい付与を停止しています。JIT 管理者に連絡してください。</MessageBarBody>
        </MessageBar>
      )}
      {data && (
        <>
          <TabList selectedValue={tab} onTabSelect={(_, d) => { setTab(d.value as TabKey); setMessage(null); }}>
            <Tab value="request">申請</Tab>
            {data.me.is_approver && <Tab value="approvals">承認{data.approvals.length ? `（${data.approvals.length}）` : ""}</Tab>}
            {data.me.is_admin && <Tab value="definitions">定義</Tab>}
            {data.me.is_admin && <Tab value="monitor">監視</Tab>}
            {data.me.is_admin && <Tab value="audit">履歴・監査</Tab>}
          </TabList>
          {tab === "request" && <RequestTab data={data} now={now} reload={reload} notify={notify} />}
          {tab === "approvals" && data.me.is_approver && <ApprovalsTab data={data} reload={reload} notify={notify} />}
          {tab === "definitions" && data.me.is_admin && <DefinitionsTab limit={data.limits.max_minutes} notify={notify} />}
          {tab === "monitor" && data.me.is_admin && <MonitorTab now={now} notify={notify} />}
          {tab === "audit" && data.me.is_admin && <AuditTab />}
        </>
      )}
    </div>
  );
}
