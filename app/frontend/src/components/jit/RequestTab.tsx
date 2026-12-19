import { useState } from "react";
import {
  Body1, Button, Caption1, Checkbox, Dialog, DialogActions, DialogBody, DialogContent, DialogSurface, DialogTitle,
  Dropdown, Field, MessageBar, MessageBarBody, Option, Subtitle2, Table, TableBody, TableCell, TableHeader,
  TableHeaderCell, TableRow, Textarea,
} from "@fluentui/react-components";
import { Key20Regular } from "@fluentui/react-icons";
import {
  JitDefinitionOption, JitOverview, JitRequest, cancelJitRequest, createJitRequest, endJitRequest,
} from "../../api/jit";
import { acquireStepUpToken } from "../../auth/stepUp";
import { fmtDateTime } from "../../util/format";
import ActionDialog from "./ActionDialog";
import {
  RoleBadges, StatusBadge, durationOptions, endReasonLabels, errorText, failureLabel, minutesLabel, remaining,
  useJitStyles,
} from "./shared";

function RequestDialog({ definition, minMinutes, onClose, onDone }: {
  definition: JitDefinitionOption; minMinutes: number; onClose: () => void; onDone: (message: string) => void;
}) {
  const s = useJitStyles();
  const options = durationOptions(minMinutes, definition.max_minutes);
  const [minutes, setMinutes] = useState(
    options.includes(definition.default_minutes) ? definition.default_minutes : options[0]);
  const [justification, setJustification] = useState("");
  const [selfApprove, setSelfApprove] = useState(definition.can_self_approve);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const valid = justification.trim().length >= 10;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const token = await acquireStepUpToken();
      const result = await createJitRequest({
        definition_id: definition.id, minutes, justification: justification.trim(),
        self_approve: definition.can_self_approve && selfApprove,
      }, token);
      onDone(result.status === "approved"
        ? "自己承認しました。まもなく付与されます（反映に数分かかることがあります）。"
        : "申請しました。承認されると付与されます。");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(_, d) => { if (!d.open && !busy) onClose(); }}>
      <DialogSurface>
        <DialogBody>
          <DialogTitle>{definition.name} を申請</DialogTitle>
          <DialogContent className={s.form}>
            <RoleBadges roles={definition.roles} />
            {definition.description && <Body1>{definition.description}</Body1>}
            <Field label="有効時間" hint={`承認後、付与された時点から数えます（最大 ${minutesLabel(definition.max_minutes)}）。`}>
              <Dropdown value={minutesLabel(minutes)} selectedOptions={[String(minutes)]}
                onOptionSelect={(_, d) => d.optionValue && setMinutes(Number(d.optionValue))}>
                {options.map((m) => <Option key={m} value={String(m)}>{minutesLabel(m)}</Option>)}
              </Dropdown>
            </Field>
            <Field label="理由（10 文字以上）" required
              validationMessage={justification && !valid ? "10 文字以上で入力してください。" : undefined}>
              <Textarea value={justification} maxLength={1000} resize="vertical"
                placeholder="例: Power Platform の環境設定変更（チケット番号 …）"
                onChange={(_, d) => setJustification(d.value)} />
            </Field>
            {definition.can_self_approve && (
              <Checkbox checked={selfApprove} onChange={(_, d) => setSelfApprove(!!d.checked)}
                label="自分で承認して申請する（この定義では自己承認が許可されています）" />
            )}
            <Caption1 className={s.note}>
              送信前にパスキーでの再認証を求めます。{definition.revoke_sessions
                ? "終了時にはすべてのサインインセッションが失効し、再サインインが必要になります。" : ""}
            </Caption1>
            {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
          </DialogContent>
          <DialogActions>
            <Button onClick={onClose} disabled={busy}>キャンセル</Button>
            <Button appearance="primary" icon={<Key20Regular />} disabled={busy || !valid}
              onClick={() => void submit()}>
              {busy ? "処理中…" : "パスキーで確認して申請"}
            </Button>
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
}

export default function RequestTab({ data, now, reload, notify }: {
  data: JitOverview; now: number; reload: () => Promise<void>; notify: (message: string) => void;
}) {
  const s = useJitStyles();
  const [selected, setSelected] = useState<JitDefinitionOption | null>(null);
  const [action, setAction] = useState<{ kind: "cancel" | "end"; request: JitRequest } | null>(null);
  const openIds = new Set(data.my_requests
    .filter((r) => ["pending", "approved", "activating", "active"].includes(r.status))
    .map((r) => r.definition_id));

  return (
    <div className={s.section}>
      <Subtitle2>申請できる特権ロール</Subtitle2>
      {data.me.protected && (
        <MessageBar intent="warning"><MessageBarBody>このアカウントは緊急用として JIT の対象外です。</MessageBarBody></MessageBar>
      )}
      {data.definitions.length === 0 ? (
        <Body1 className={s.note}>申請できる定義はありません。対象グループへの追加は JIT 管理者に依頼してください。</Body1>
      ) : (
        <div className={s.cards}>
          {data.definitions.map((d) => (
            <div key={d.id} className={s.card}>
              <Subtitle2>{d.name}</Subtitle2>
              <RoleBadges roles={d.roles} />
              {d.description && <Caption1>{d.description}</Caption1>}
              <Caption1 className={s.note}>
                最大 {minutesLabel(d.max_minutes)} ・ {d.can_self_approve ? "自己承認可" : "承認者の承認が必要"}
              </Caption1>
              <div className={s.actions}>
                <Button appearance="primary" disabled={openIds.has(d.id) || !d.attested}
                  onClick={() => setSelected(d)}>
                  申請
                </Button>
                {openIds.has(d.id) && <Caption1 className={s.note}>進行中の申請があります</Caption1>}
                {!d.attested && <Caption1 className={s.note}>定義の検証待ち</Caption1>}
              </div>
            </div>
          ))}
        </div>
      )}

      <Subtitle2>自分の申請</Subtitle2>
      {data.my_requests.length === 0 ? (
        <Body1 className={s.note}>申請はまだありません。</Body1>
      ) : (
        <div className={s.scroll}>
          <Table aria-label="自分の申請" size="small">
            <TableHeader>
              <TableRow>
                <TableHeaderCell>定義</TableHeaderCell>
                <TableHeaderCell>状態</TableHeaderCell>
                <TableHeaderCell>時間</TableHeaderCell>
                <TableHeaderCell>申請日時</TableHeaderCell>
                <TableHeaderCell>詳細</TableHeaderCell>
                <TableHeaderCell>操作</TableHeaderCell>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.my_requests.map((r) => (
                <TableRow key={r.id}>
                  <TableCell className={s.wrap}>{r.definition_name ?? r.definition_id}<RoleBadges roles={r.roles} /></TableCell>
                  <TableCell><StatusBadge request={r} /></TableCell>
                  <TableCell>{minutesLabel(r.minutes)}</TableCell>
                  <TableCell>{fmtDateTime(r.created_at)}</TableCell>
                  <TableCell className={s.wrap}>
                    {r.status === "active" && <>{remaining(r.expires_at, now)}（{fmtDateTime(r.expires_at)} まで）</>}
                    {r.status === "pending" && <>承認期限 {fmtDateTime(r.approval_deadline)}</>}
                    {r.status === "ended" && <>{endReasonLabels[r.end_reason ?? ""] ?? r.end_reason}</>}
                    {r.status === "rejected" && <>却下: {r.decision_comment}</>}
                    {r.status === "failed" && <>{failureLabel(r.failure_code)}</>}
                    {r.approver_name && r.status !== "rejected" && (
                      <Caption1 className={s.note}> 承認: {r.self_approved ? "自己承認" : r.approver_name}</Caption1>
                    )}
                  </TableCell>
                  <TableCell>
                    {r.status === "pending" && (
                      <Button size="small" onClick={() => setAction({ kind: "cancel", request: r })}>取り消し</Button>
                    )}
                    {["approved", "activating", "active"].includes(r.status) && !r.end_requested_at && (
                      <Button size="small" onClick={() => setAction({ kind: "end", request: r })}>早期終了</Button>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      {selected && (
        <RequestDialog definition={selected} minMinutes={data.limits.min_minutes} onClose={() => setSelected(null)}
          onDone={(message) => { setSelected(null); notify(message); void reload(); }} />
      )}
      <ActionDialog open={!!action} onClose={() => setAction(null)}
        title={action?.kind === "cancel" ? "申請を取り消す" : "権限を早期終了する"}
        message={action?.kind === "cancel"
          ? "この申請を取り消します。"
          : "付与されたロールを削除します。作業が終わっていることを確認してください。"}
        confirmLabel={action?.kind === "cancel" ? "取り消す" : "終了する"}
        comment={action?.kind === "end" ? "optional" : "none"}
        onConfirm={async (comment) => {
          if (!action) return;
          if (action.kind === "cancel") await cancelJitRequest(action.request.id);
          else await endJitRequest(action.request.id, comment);
          notify(action.kind === "cancel" ? "申請を取り消しました。" : "終了を受け付けました。まもなくロールが削除されます。");
          await reload();
        }} />
    </div>
  );
}
