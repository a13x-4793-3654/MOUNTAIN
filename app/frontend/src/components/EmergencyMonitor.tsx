import { useEffect, useState } from "react";
import { InteractionStatus } from "@azure/msal-browser";
import { useMsal } from "@azure/msal-react";
import {
  Badge, Body1, Button, Caption1, MessageBar, MessageBarBody, Spinner, Subtitle2,
  Table, TableBody, TableCell, TableHeader, TableHeaderCell, TableRow, makeStyles, tokens,
} from "@fluentui/react-components";
import { ArrowClockwise20Regular } from "@fluentui/react-icons";
import { EmergencyMonitorSnapshot, fetchEmergencyMonitor } from "../api/emergencyMonitor";
import { fmtDateTime } from "../util/format";
import { useActiveAccountIdentity } from "../auth/useActiveAccountIdentity";

const collectionLabels: Record<EmergencyMonitorSnapshot["collection_status"], string> = {
  disabled: "監視無効", not_started: "収集未完了", healthy: "収集正常",
  stale: "収集結果が古い", error: "収集エラー",
};
const notificationLabels = {
  pending: "送信待ち", retrying: "再試行待ち", accepted: "送信受付", failed: "送信失敗",
};
const deliveryLabels: Record<EmergencyMonitorSnapshot["notification_status"], string> = {
  disabled: "通知無効", not_started: "通知未確認", healthy: "通知処理正常", degraded: "通知要確認",
};
const useStyles = makeStyles({
  root: { display: "grid", gridTemplateColumns: "minmax(0, 1fr)", minWidth: 0, rowGap: "16px", padding: "12px 4px" },
  toolbar: { display: "flex", alignItems: "center", flexWrap: "wrap", gap: "12px" },
  summary: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(240px, 1fr))", minWidth: 0, gap: "12px" },
  card: {
    padding: "12px", border: `1px solid ${tokens.colorNeutralStroke2}`,
    borderRadius: tokens.borderRadiusMedium, display: "grid", minWidth: 0, rowGap: "8px", alignContent: "start",
  },
  section: { display: "grid", rowGap: "8px", minWidth: 0 },
  details: { margin: 0, display: "grid", rowGap: "4px" },
  value: { margin: "0 0 8px", overflowWrap: "anywhere" },
  scroll: { overflowX: "auto" },
  wrap: { overflowWrap: "anywhere", minWidth: "130px", maxWidth: "340px" },
  note: { color: tokens.colorNeutralForeground3 },
  pager: { display: "flex", alignItems: "center", flexWrap: "wrap", gap: "8px" },
});

function Pagination({ label, offset, total, size, loading, onChange }: {
  label: string; offset: number; total: number; size: number; loading: boolean;
  onChange: (offset: number) => void;
}) {
  const s = useStyles();
  return (
    <nav aria-label={`${label}のページ切替`} className={s.pager}>
      <Button disabled={loading || offset === 0} onClick={() => onChange(Math.max(0, offset - size))}>
        {label}の前へ
      </Button>
      <Caption1>
        {total === 0 ? "0 件" : `${offset + 1}–${Math.min(offset + size, total)} / ${total} 件`}
      </Caption1>
      <Button disabled={loading || offset + size >= total} onClick={() => onChange(offset + size)}>
        {label}の次へ
      </Button>
    </nav>
  );
}

export default function EmergencyMonitor() {
  const identity = useActiveAccountIdentity();
  const { inProgress } = useMsal();
  if (inProgress === InteractionStatus.Logout) return <Spinner label="サインアウトしています…" />;
  return <MonitorView key={identity} />;
}

function MonitorView() {
  const s = useStyles();
  const [data, setData] = useState<EmergencyMonitorSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [eventsOffset, setEventsOffset] = useState(0);
  const [notificationsOffset, setNotificationsOffset] = useState(0);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    let active = true;
    let inFlight = false;
    let request: AbortController | undefined;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      setLoading(true);
      const controller = new AbortController();
      request = controller;
      let deadline: number | undefined;
      try {
        const snapshot = await Promise.race([
          fetchEmergencyMonitor(eventsOffset, notificationsOffset, controller.signal),
          new Promise<never>((_, reject) => {
            deadline = window.setTimeout(() => {
              reject(new Error("監視状態の取得がタイムアウトしました。"));
              controller.abort();
            }, 15_000);
          }),
        ]);
        if (active) {
          setData(snapshot);
          setError(null);
          // Retention can remove the last page while an administrator is viewing it.
          if (eventsOffset > 0 && eventsOffset >= snapshot.event_total) setEventsOffset(0);
          if (notificationsOffset > 0 && notificationsOffset >= snapshot.notification_total) setNotificationsOffset(0);
        }
      } catch (reason) {
        if (active) {
          setData(null);
          setError(reason instanceof Error ? reason.message : "状態を取得できませんでした。");
        }
      } finally {
        window.clearTimeout(deadline);
        inFlight = false;
        if (active) setLoading(false);
      }
    };
    void load();
    const timer = window.setInterval(() => { void load(); }, 30_000);
    return () => { active = false; request?.abort(); window.clearInterval(timer); };
  }, [eventsOffset, notificationsOffset, revision]);

  return (
    <section aria-label="緊急アカウント監視" className={s.root}>
      <div className={s.toolbar}>
        <Subtitle2 as="h2">緊急アカウント監視</Subtitle2>
        <Button icon={<ArrowClockwise20Regular />} disabled={loading} onClick={() => setRevision((value) => value + 1)}>
          監視状態を更新
        </Button>
        <Caption1 className={s.note}>表示は30秒ごとに更新します。日時は端末のローカル時刻です。</Caption1>
      </div>
      {error && (
        <MessageBar intent="error" layout="multiline">
          <MessageBarBody>監視状態を取得できません。正常とは判定できません。{error}</MessageBarBody>
        </MessageBar>
      )}
      {loading && !data && <Spinner label="監視状態を読み込み中…" />}
      {loading && data && <Caption1 role="status">更新中です。直前に取得した状態を表示しています。</Caption1>}
      {data && (
        <>
          {!data.initialized && (
            <MessageBar intent="warning" layout="multiline"><MessageBarBody>
              監視用データベースは未初期化です。監視ワーカーの稼働は確認できません。
            </MessageBarBody></MessageBar>
          )}
          {data.coverage_warning_code && (
            <MessageBar intent="warning" layout="multiline"><MessageBarBody>
              過去の収集範囲に未確認の期間があります。現在の収集が正常でも、その期間のログが揃ったことは保証できません。
              確認が必要な期間の開始：{fmtDateTime(data.coverage_gap_since)} ／ {data.coverage_warning_code}
            </MessageBarBody></MessageBar>
          )}
          <div className={s.summary}>
            <section aria-label="収集状態" className={s.card}>
              <Subtitle2 as="h3">収集状態</Subtitle2>
              <Badge appearance="tint" color={data.collection_status === "healthy" ? "success" : "warning"}>
                {collectionLabels[data.collection_status]}
              </Badge>
              <Body1>最終収集成功：{fmtDateTime(data.last_success_at)}</Body1>
              <Caption1>直近の処理：{fmtDateTime(data.last_cycle_at)}</Caption1>
              {data.last_error_code && <Body1>エラーコード：{data.last_error_code}</Body1>}
              <Caption1 className={s.note}>すべての収集元の処理完了時刻で判定します。Webサーバーの稼働状態とは別です。</Caption1>
            </section>
            <section aria-label="通知状態" className={s.card}>
              <Subtitle2 as="h3">通知状態</Subtitle2>
              <Badge appearance="tint" color={data.notification_status === "healthy" ? "success" : "warning"}>
                {deliveryLabels[data.notification_status]}
              </Badge>
              <Body1>未受付：{data.pending_notifications} 件 ／ 失敗：{data.failed_notifications} 件</Body1>
              <Caption1>最も古い未受付：{fmtDateTime(data.oldest_pending_at)}</Caption1>
              <Caption1 className={s.note}>メールとTeamsチャネルメールは同じ配送基盤を使用します。</Caption1>
            </section>
            <section aria-label="監視設定" className={s.card}>
              <Subtitle2 as="h3">監視設定（参照のみ）</Subtitle2>
              <dl className={s.details}>
                <dt>対象アカウント</dt><dd className={s.value}>{data.target_upn ?? "未登録"}</dd>
                <dt>不変ユーザーID</dt><dd className={s.value}>{data.target_user_id ?? "未登録"}</dd>
                <dt>送信元</dt><dd className={s.value}>{data.sender ?? "未登録"}</dd>
                <dt>メール宛先</dt><dd className={s.value}>{data.recipients.email ?? "未登録"}</dd>
                <dt>Teamsチャネルメール</dt><dd className={s.value}>{data.recipients.teams_email ?? "未登録"}</dd>
              </dl>
              <Caption1>収集間隔：{data.poll_interval_seconds} 秒 ／ 保存期間：{data.retention_years} 年</Caption1>
              <Caption1 className={s.note}>ワーカーの設定値を表示します。変更は構成管理で行い、この画面から送信・アカウント変更は行いません。</Caption1>
            </section>
          </div>
          <MessageBar intent="info" layout="multiline"><MessageBarBody>
            対象は対話型サインインと、対象ユーザーが実行・対象となった変更や、そのID等への明示的な参照を含むディレクトリ監査です。
            非対話型サインインや、ユーザーへの明示的な参照がない全体ポリシー変更の網羅は保証しません。
            Entra側のログ到着遅延があるため、5分以内の通知保証ではありません。
          </MessageBarBody></MessageBar>
          <section aria-label="監視イベント履歴" className={s.section}>
            <Subtitle2 as="h3">監視イベント履歴</Subtitle2>
            <div className={s.scroll}>
              <Table aria-label="監視イベント" size="small">
                <TableHeader><TableRow>
                  <TableHeaderCell>発生日時 / 収集日時</TableHeaderCell>
                  <TableHeaderCell>種別 / 結果</TableHeaderCell>
                  <TableHeaderCell>操作 / アプリ</TableHeaderCell>
                  <TableHeaderCell>実行者 / IP</TableHeaderCell>
                  <TableHeaderCell>イベントID</TableHeaderCell>
                </TableRow></TableHeader>
                <TableBody>
                  {data.events.map((event) => (
                    <TableRow key={event.id}>
                      <TableCell>{fmtDateTime(event.occurred_at)}<br /><Caption1>{fmtDateTime(event.observed_at)}</Caption1></TableCell>
                      <TableCell>{event.source === "sign_ins" ? "対話型サインイン" : "ディレクトリ監査"}<br />{event.outcome}</TableCell>
                      <TableCell className={s.wrap}>{event.activity}<br /><Caption1>{event.app_display_name ?? "—"}</Caption1></TableCell>
                      <TableCell className={s.wrap}>{event.actor ?? "—"}<br /><Caption1>{event.ip_address ?? "—"}</Caption1></TableCell>
                      <TableCell className={s.wrap}>{event.id}<br /><Caption1>元ID：{event.source_id}</Caption1></TableCell>
                    </TableRow>
                  ))}
                  {data.events.length === 0 && <TableRow><TableCell colSpan={5}>保存されたイベントはありません。収集が正常かは上の状態を確認してください。</TableCell></TableRow>}
                </TableBody>
              </Table>
            </div>
            <Pagination label="イベント" offset={data.events_offset} total={data.event_total}
              size={data.page_size} loading={loading} onChange={setEventsOffset} />
          </section>
          <section aria-label="監視通知履歴" className={s.section}>
            <Subtitle2 as="h3">監視通知履歴</Subtitle2>
            <Caption1>
              「送信受付」はMicrosoft Graphが要求を受け付けた状態で、メール受信・Teams表示の完了は示しません。
              通信切断などで結果が不明な場合、再試行による重複通知が起こることがあります。
            </Caption1>
            <div className={s.scroll}>
              <Table aria-label="監視通知" size="small">
                <TableHeader><TableRow>
                  <TableHeaderCell>宛先</TableHeaderCell>
                  <TableHeaderCell>状態 / 試行回数</TableHeaderCell>
                  <TableHeaderCell>最終試行 / 受付日時</TableHeaderCell>
                  <TableHeaderCell>エラー / 次回試行</TableHeaderCell>
                  <TableHeaderCell>イベントID</TableHeaderCell>
                </TableRow></TableHeader>
                <TableBody>
                  {data.notifications.map((notification) => (
                    <TableRow key={notification.id}>
                      <TableCell className={s.wrap}>
                        {notification.channel === "email" ? "メール" : "Teamsチャネルメール"}<br />{notification.recipient}
                      </TableCell>
                      <TableCell>
                        <Badge appearance="tint" color={notification.status === "accepted" ? "informative" : "warning"}>
                          {notificationLabels[notification.status]}
                        </Badge><br /><Caption1>{notification.attempts} 回</Caption1>
                      </TableCell>
                      <TableCell>{fmtDateTime(notification.last_attempt_at)}<br /><Caption1>{fmtDateTime(notification.accepted_at)}</Caption1></TableCell>
                      <TableCell className={s.wrap}>{notification.last_error_code ?? "—"}<br /><Caption1>{fmtDateTime(notification.next_attempt_at)}</Caption1></TableCell>
                      <TableCell className={s.wrap}>{notification.event_id}</TableCell>
                    </TableRow>
                  ))}
                  {data.notifications.length === 0 && <TableRow><TableCell colSpan={5}>通知の記録はありません。</TableCell></TableRow>}
                </TableBody>
              </Table>
            </div>
            <Pagination label="通知" offset={data.notifications_offset} total={data.notification_total}
              size={data.page_size} loading={loading} onChange={setNotificationsOffset} />
          </section>
        </>
      )}
    </section>
  );
}
