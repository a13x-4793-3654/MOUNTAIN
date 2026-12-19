import { useEffect, useState } from "react";
import {
  Badge, Body1, Button, Caption1, MessageBar, MessageBarBody, Spinner, Subtitle2, Table, TableBody, TableCell,
  TableHeader, TableHeaderCell, TableRow,
} from "@fluentui/react-components";
import { ArrowClockwise20Regular } from "@fluentui/react-icons";
import { JitMonitor, JitRequest, acknowledgeJitAlert, endJitRequest, fetchJitMonitor } from "../../api/jit";
import { fmtDateTime } from "../../util/format";
import ActionDialog from "./ActionDialog";
import { RoleBadges, StatusBadge, errorText, remaining, useJitStyles } from "./shared";

const severityColor = { info: "informative", warning: "warning", critical: "danger" } as const;

export default function MonitorTab({ now, notify }: { now: number; notify: (message: string) => void }) {
  const s = useJitStyles();
  const [data, setData] = useState<JitMonitor | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<JitRequest | null>(null);

  const load = async () => {
    try {
      setData(await fetchJitMonitor());
      setError(null);
    } catch (e) {
      setError(errorText(e));
    }
  };
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { void load(); }, 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const acknowledge = async (id: string) => {
    try {
      await acknowledgeJitAlert(id);
      await load();
    } catch (e) {
      setError(errorText(e));
    }
  };

  if (!data && !error) return <Spinner label="監視状態を読み込み中…" />;
  const worker = data?.worker;
  const open = data?.alerts.filter((a) => !a.acknowledged_at) ?? [];

  return (
    <div className={s.section}>
      <div className={s.actions}>
        <Subtitle2>付与ワーカー</Subtitle2>
        <Button size="small" icon={<ArrowClockwise20Regular />} onClick={() => void load()}>更新</Button>
      </div>
      {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {worker && (
        <div className={s.cards}>
          <div className={s.card}>
            <Caption1>稼働状態</Caption1>
            <Badge appearance="filled" color={worker.healthy ? "success" : "danger"}>{worker.healthy ? "正常" : "応答なし"}</Badge>
            <Caption1 className={s.note}>最終応答 {fmtDateTime(worker.heartbeat_at)} / 最終成功 {fmtDateTime(worker.last_success_at)}</Caption1>
            {worker.last_error_code && <Caption1>直近のエラー: {worker.last_error_code}</Caption1>}
          </div>
          <div className={s.card}>
            <Caption1>再認証ポリシー（条件付きアクセス）</Caption1>
            <Badge appearance="filled" color={worker.policy_ok ? "success" : "danger"}>
              {worker.policy_ok ? "確認済み" : worker.policy_ok === false ? "要確認（付与停止中）" : "未確認"}
            </Badge>
            <Caption1 className={s.note}>確認 {fmtDateTime(worker.policy_checked_at)} {worker.policy_error ?? ""}</Caption1>
          </div>
          <div className={s.card}>
            <Caption1>照合・通知</Caption1>
            <Caption1 className={s.note}>最終照合 {fmtDateTime(worker.last_reconcile_at)} / ロール一覧 {fmtDateTime(worker.last_catalog_at)}</Caption1>
            <Caption1 className={s.note}>
              通知: 送信待ち {data?.outbox.pending ?? 0} 件 / 失敗 {data?.outbox.failed ?? 0} 件
            </Caption1>
          </div>
        </div>
      )}

      <Subtitle2>警告（未確認 {open.length} 件）</Subtitle2>
      {data && data.alerts.length === 0 ? <Body1 className={s.note}>警告はありません。</Body1> : (
        <div className={s.scroll}>
          <Table aria-label="警告" size="small">
            <TableHeader><TableRow>
              <TableHeaderCell>日時</TableHeaderCell><TableHeaderCell>重要度</TableHeaderCell>
              <TableHeaderCell>内容</TableHeaderCell><TableHeaderCell>確認</TableHeaderCell>
            </TableRow></TableHeader>
            <TableBody>
              {data?.alerts.map((a) => (
                <TableRow key={a.id}>
                  <TableCell>{fmtDateTime(a.at)}</TableCell>
                  <TableCell><Badge appearance="tint" color={severityColor[a.severity]}>{a.severity}</Badge></TableCell>
                  <TableCell className={s.wrap}>{a.message}<Caption1 className={s.note}> {a.kind}</Caption1></TableCell>
                  <TableCell>
                    {a.acknowledged_at
                      ? <Caption1>{a.acknowledged_by_name} {fmtDateTime(a.acknowledged_at)}</Caption1>
                      : <Button size="small" onClick={() => void acknowledge(a.id)}>確認済みにする</Button>}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      <Subtitle2>付与中・付与待ち</Subtitle2>
      {data && data.active.length === 0 ? <Body1 className={s.note}>付与中の権限はありません。</Body1> : (
        <div className={s.scroll}>
          <Table aria-label="付与中の権限" size="small">
            <TableHeader><TableRow>
              <TableHeaderCell>対象者</TableHeaderCell><TableHeaderCell>ロール</TableHeaderCell>
              <TableHeaderCell>状態</TableHeaderCell><TableHeaderCell>期限</TableHeaderCell>
              <TableHeaderCell>承認者</TableHeaderCell><TableHeaderCell>操作</TableHeaderCell>
            </TableRow></TableHeader>
            <TableBody>
              {data?.active.map((r) => (
                <TableRow key={r.id}>
                  <TableCell className={s.wrap}>{r.requester_name}<Caption1 className={s.note}> {r.requester_upn}</Caption1></TableCell>
                  <TableCell className={s.wrap}><RoleBadges roles={r.roles} /></TableCell>
                  <TableCell><StatusBadge request={r} /></TableCell>
                  <TableCell>{r.status === "active" ? `${remaining(r.expires_at, now)}（${fmtDateTime(r.expires_at)}）` : "—"}</TableCell>
                  <TableCell>{r.self_approved ? "自己承認" : r.approver_name}</TableCell>
                  <TableCell>
                    {!r.end_requested_at && <Button size="small" onClick={() => setRevoking(r)}>取り消す</Button>}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      <Subtitle2>JIT 以外の割り当て（常設・想定外）</Subtitle2>
      <Caption1 className={s.note}>
        監視対象ロールの常設割り当てです。「新規」は監視開始後に JIT 以外で追加されたものです。
        JIT の動作確認後、緊急用アカウント以外の常設割り当ては段階的に削除してください。
      </Caption1>
      {data && data.standing.length === 0 ? <Body1 className={s.note}>該当なし</Body1> : (
        <div className={s.scroll}>
          <Table aria-label="常設の割り当て" size="small">
            <TableHeader><TableRow>
              <TableHeaderCell>ロール</TableHeaderCell><TableHeaderCell>割り当て先</TableHeaderCell>
              <TableHeaderCell>区分</TableHeaderCell><TableHeaderCell>初回検出</TableHeaderCell>
            </TableRow></TableHeader>
            <TableBody>
              {data?.standing.map((a) => (
                <TableRow key={a.assignment_id}>
                  <TableCell>{a.role_name}</TableCell>
                  <TableCell className={s.wrap}>
                    {a.principal_name}<Caption1 className={s.note}> {a.principal_upn ?? a.principal_type}</Caption1>
                  </TableCell>
                  <TableCell>
                    {a.protected ? <Badge appearance="tint" color="informative">緊急用（維持）</Badge>
                      : a.status === "new" ? <Badge appearance="tint" color="danger">新規</Badge>
                        : <Badge appearance="tint" color="warning">常設</Badge>}
                  </TableCell>
                  <TableCell>{fmtDateTime(a.first_seen)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      <ActionDialog open={!!revoking} onClose={() => setRevoking(null)} title="権限を取り消す"
        message={`${revoking?.requester_name ?? ""} さんに付与した「${revoking?.definition_name ?? ""}」を取り消します。本人と管理者に通知されます。`}
        confirmLabel="取り消す" comment="required"
        onConfirm={async (comment) => {
          if (!revoking) return;
          await endJitRequest(revoking.id, comment);
          notify("取り消しを受け付けました。まもなくロールが削除されます。");
          await load();
        }} />
    </div>
  );
}
