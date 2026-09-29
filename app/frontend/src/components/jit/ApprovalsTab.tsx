import { useState } from "react";
import {
  Body1, Button, Caption1, MessageBar, MessageBarBody, Subtitle2, Table, TableBody, TableCell, TableHeader,
  TableHeaderCell, TableRow,
} from "@fluentui/react-components";
import { Key20Regular } from "@fluentui/react-icons";
import { JitOverview, JitRequest, approveJitRequest, rejectJitRequest } from "../../api/jit";
import { acquireStepUpToken } from "../../auth/stepUp";
import { fmtDateTime } from "../../util/format";
import ActionDialog from "./ActionDialog";
import { RoleBadges, errorText, minutesLabel, useJitStyles } from "./shared";

export default function ApprovalsTab({ data, reload, notify }: {
  data: JitOverview; reload: () => Promise<void>; notify: (message: string) => void;
}) {
  const s = useJitStyles();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [rejecting, setRejecting] = useState<JitRequest | null>(null);

  const approve = async (request: JitRequest) => {
    setBusy(request.id);
    setError(null);
    try {
      const token = await acquireStepUpToken();
      const result = await approveJitRequest(request.id, "", token);
      notify(result.status === "expired" ? "承認期限を過ぎていたため承認できませんでした。" : "承認しました。まもなく付与されます。");
      await reload();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className={s.section}>
      <Subtitle2>承認待ちの申請</Subtitle2>
      <Caption1 className={s.note}>承認にはパスキーでの再認証が必要です。理由と対象ロールを確認してから承認してください。</Caption1>
      {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {data.approvals.length === 0 ? (
        <Body1 className={s.note}>承認待ちの申請はありません。</Body1>
      ) : (
        <div className={s.scroll}>
          <Table aria-label="承認待ちの申請" size="small">
            <TableHeader>
              <TableRow>
                <TableHeaderCell>申請者</TableHeaderCell>
                <TableHeaderCell>定義・ロール</TableHeaderCell>
                <TableHeaderCell>時間</TableHeaderCell>
                <TableHeaderCell>理由</TableHeaderCell>
                <TableHeaderCell>承認期限</TableHeaderCell>
                <TableHeaderCell>操作</TableHeaderCell>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.approvals.map((r) => (
                <TableRow key={r.id}>
                  <TableCell className={s.wrap}>
                    {r.requester_name}
                    <Caption1 className={s.note}> {r.requester_upn}</Caption1>
                    {r.requester_oid === data.me.oid && <Caption1> （自分の申請）</Caption1>}
                  </TableCell>
                  <TableCell className={s.wrap}>{r.definition_name}<RoleBadges roles={r.roles} /></TableCell>
                  <TableCell>{minutesLabel(r.minutes)}</TableCell>
                  <TableCell className={s.wrap}>{r.justification}</TableCell>
                  <TableCell>{r.approval_overdue ? "期限切れ" : fmtDateTime(r.approval_deadline)}</TableCell>
                  <TableCell>
                    <div className={s.actions}>
                      <Button size="small" appearance="primary" icon={<Key20Regular />}
                        disabled={busy !== null || r.approval_overdue} onClick={() => void approve(r)}>
                        {busy === r.id ? "処理中…" : "承認"}
                      </Button>
                      <Button size="small" disabled={busy !== null} onClick={() => setRejecting(r)}>却下</Button>
                    </div>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      <ActionDialog open={!!rejecting} onClose={() => setRejecting(null)} title="申請を却下する"
        message={`${rejecting?.requester_name ?? ""} さんの「${rejecting?.definition_name ?? ""}」申請を却下します。`}
        confirmLabel="却下する" comment="required"
        onConfirm={async (comment) => {
          if (!rejecting) return;
          await rejectJitRequest(rejecting.id, comment);
          notify("却下しました。");
          await reload();
        }} />
    </div>
  );
}
