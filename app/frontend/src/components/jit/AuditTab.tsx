import { useEffect, useState } from "react";
import {
  Badge, Button, Caption1, Dropdown, MessageBar, MessageBarBody, Option, Spinner, Subtitle2, Table, TableBody,
  TableCell, TableHeader, TableHeaderCell, TableRow,
} from "@fluentui/react-components";
import { JitAudit, JitRequest, fetchJitAudit, fetchJitRequests } from "../../api/jit";
import { fmtDateTime } from "../../util/format";
import {
  RoleBadges, StatusBadge, endReasonLabels, errorText, failureLabel, minutesLabel, statusLabels, useJitStyles,
} from "./shared";

const actionLabels: Record<string, string> = {
  "definition.create": "定義の作成", "definition.update": "定義の更新", "definition.attested": "定義の検証",
  "definition.attestation_failed": "定義の検証失敗", "request.create": "申請", "request.approve": "承認",
  "request.reject": "却下", "request.cancel": "取り消し", "request.cancelled": "取り消し（自動）",
  "request.expired": "承認期限切れ", "request.activated": "付与", "request.failed": "付与失敗",
  "request.end_requested": "終了の要求", "request.ended": "終了", "alert.raised": "警告",
  "alert.acknowledged": "警告の確認", "standing.removed": "常設割り当ての削除を検出",
};

function Pager({ offset, total, onChange }: { offset: number; total: number; onChange: (o: number) => void }) {
  const s = useJitStyles();
  return (
    <div className={s.actions}>
      <Button size="small" disabled={offset === 0} onClick={() => onChange(Math.max(0, offset - 50))}>前へ</Button>
      <Caption1>{total === 0 ? "0 件" : `${offset + 1}–${Math.min(offset + 50, total)} / ${total} 件`}</Caption1>
      <Button size="small" disabled={offset + 50 >= total} onClick={() => onChange(offset + 50)}>次へ</Button>
    </div>
  );
}

export default function AuditTab() {
  const s = useJitStyles();
  const [audit, setAudit] = useState<JitAudit | null>(null);
  const [auditOffset, setAuditOffset] = useState(0);
  const [requests, setRequests] = useState<{ total: number; items: JitRequest[] } | null>(null);
  const [status, setStatus] = useState("");
  const [requestOffset, setRequestOffset] = useState(0);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchJitAudit(auditOffset).then(setAudit).catch((e) => setError(errorText(e)));
  }, [auditOffset]);
  useEffect(() => {
    fetchJitRequests(status, requestOffset).then(setRequests).catch((e) => setError(errorText(e)));
  }, [status, requestOffset]);

  return (
    <div className={s.section}>
      {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      <Subtitle2>申請履歴</Subtitle2>
      <div className={s.actions}>
        <Dropdown aria-label="状態で絞り込み" value={status ? (status === "open" ? "進行中" : statusLabels[status as JitRequest["status"]]) : "すべて"}
          selectedOptions={[status]} onOptionSelect={(_, d) => { setStatus(d.optionValue ?? ""); setRequestOffset(0); }}>
          <Option value="">すべて</Option>
          <Option value="open">進行中</Option>
          {Object.entries(statusLabels).map(([k, v]) => <Option key={k} value={k}>{v}</Option>)}
        </Dropdown>
      </div>
      {!requests ? <Spinner size="tiny" /> : (
        <>
          <div className={s.scroll}>
            <Table aria-label="申請履歴" size="small">
              <TableHeader><TableRow>
                <TableHeaderCell>申請日時</TableHeaderCell><TableHeaderCell>申請者</TableHeaderCell>
                <TableHeaderCell>定義・ロール</TableHeaderCell><TableHeaderCell>時間</TableHeaderCell>
                <TableHeaderCell>状態</TableHeaderCell><TableHeaderCell>理由・結果</TableHeaderCell>
              </TableRow></TableHeader>
              <TableBody>
                {requests.items.map((r) => (
                  <TableRow key={r.id}>
                    <TableCell>{fmtDateTime(r.created_at)}</TableCell>
                    <TableCell className={s.wrap}>{r.requester_name}</TableCell>
                    <TableCell className={s.wrap}>{r.definition_name}<RoleBadges roles={r.roles} /></TableCell>
                    <TableCell>{minutesLabel(r.minutes)}</TableCell>
                    <TableCell><StatusBadge request={r} /></TableCell>
                    <TableCell className={s.wrap}>
                      {r.justification}
                      <Caption1 className={s.note}>
                        {" "}{r.approver_name ? `承認: ${r.self_approved ? "自己承認" : r.approver_name}` : ""}
                        {r.end_reason ? ` / 終了: ${endReasonLabels[r.end_reason] ?? r.end_reason}` : ""}
                        {r.failure_code ? ` / ${failureLabel(r.failure_code)}` : ""}
                      </Caption1>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
          <Pager offset={requestOffset} total={requests.total} onChange={setRequestOffset} />
        </>
      )}

      <Subtitle2>監査ログ</Subtitle2>
      {audit && (
        <div className={s.actions}>
          <Badge appearance="filled" color={audit.chain.ok ? "success" : "danger"}>
            {audit.chain.ok ? "改ざん検知: 異常なし" : `改ざんの可能性（#${audit.chain.first_invalid_seq}）`}
          </Badge>
          <Caption1 className={s.note}>各記録は直前の記録のハッシュを含むため、途中の書き換えや削除を検出できます。</Caption1>
        </div>
      )}
      {!audit ? <Spinner size="tiny" /> : (
        <>
          <div className={s.scroll}>
            <Table aria-label="監査ログ" size="small">
              <TableHeader><TableRow>
                <TableHeaderCell>#</TableHeaderCell><TableHeaderCell>日時</TableHeaderCell>
                <TableHeaderCell>操作者</TableHeaderCell><TableHeaderCell>操作</TableHeaderCell>
                <TableHeaderCell>内容</TableHeaderCell>
              </TableRow></TableHeader>
              <TableBody>
                {audit.items.map((e) => (
                  <TableRow key={e.seq}>
                    <TableCell>{e.seq}</TableCell>
                    <TableCell>{fmtDateTime(e.at)}</TableCell>
                    <TableCell>{e.actor_type === "user" ? e.actor_name : e.actor_type === "worker" ? "付与ワーカー" : "システム"}</TableCell>
                    <TableCell>{actionLabels[e.action] ?? e.action}</TableCell>
                    <TableCell className={s.mono}>{JSON.stringify(e.detail)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
          <Pager offset={auditOffset} total={audit.total} onChange={setAuditOffset} />
        </>
      )}
    </div>
  );
}
