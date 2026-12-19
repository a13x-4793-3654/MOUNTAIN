import { useEffect, useMemo, useState } from "react";
import {
  Badge, Body1, Button, Caption1, Checkbox, Dialog, DialogActions, DialogBody, DialogContent, DialogSurface,
  DialogTitle, Field, Input, Label, MessageBar, MessageBarBody, Spinner, Subtitle2, Switch, Table, TableBody, TableCell,
  TableHeader, TableHeaderCell, TableRow, Textarea, makeStyles, tokens,
} from "@fluentui/react-components";
import { Add20Regular, Key20Regular } from "@fluentui/react-icons";
import {
  JitAdminDefinition, JitAdminDefinitions, JitDefinitionContent, JitRole, fetchJitDefinitions, saveJitDefinition,
} from "../../api/jit";
import { acquireStepUpToken } from "../../auth/stepUp";
import { fmtDateTime } from "../../util/format";
import { RoleBadges, errorText, minutesLabel, useJitStyles } from "./shared";

const GUID = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
const useStyles = makeStyles({
  roleList: {
    maxHeight: "220px", overflowY: "auto", border: `1px solid ${tokens.colorNeutralStroke2}`,
    borderRadius: tokens.borderRadiusMedium, padding: "4px 8px", display: "grid",
  },
  surface: { maxWidth: "720px", width: "100%" },
});

const EMPTY: JitDefinitionContent = {
  name: "", description: "", role_ids: [], eligible_group_id: "", approver_group_id: "", exclude_group_ids: [],
  allow_self_approval: false, revoke_sessions: false, enabled: true, default_minutes: 60, max_minutes: 480,
};

function splitIds(value: string): string[] {
  return value.split(/[\s,]+/).map((v) => v.trim().toLowerCase()).filter(Boolean);
}

function DefinitionDialog({ initial, roles, limit, onClose, onSaved }: {
  initial: JitAdminDefinition | null; roles: JitRole[]; limit: number; onClose: () => void; onSaved: () => void;
}) {
  const s = useJitStyles();
  const local = useStyles();
  const start = initial?.content ?? { ...EMPTY, max_minutes: Math.min(EMPTY.max_minutes, limit) };
  const [form, setForm] = useState<JitDefinitionContent>(start);
  const [excluded, setExcluded] = useState(start.exclude_group_ids.join("\n"));
  const [manualRoles, setManualRoles] = useState(roles.length ? "" : start.role_ids.join("\n"));
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = <K extends keyof JitDefinitionContent>(key: K, value: JitDefinitionContent[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const visible = useMemo(() => roles.filter((r) =>
    !query || r.name.toLowerCase().includes(query.toLowerCase()) || r.id.includes(query.toLowerCase())), [roles, query]);
  const roleIds = roles.length ? form.role_ids : splitIds(manualRoles);
  const excludeIds = splitIds(excluded);
  const problems = [
    !form.name.trim() && "名称を入力してください。",
    (roleIds.length === 0 || roleIds.length > 10) && "ロールを 1〜10 件選択してください。",
    roleIds.some((id) => !GUID.test(id)) && "ロールIDの形式が正しくありません。",
    !GUID.test(form.eligible_group_id.trim()) && "対象グループのオブジェクトIDを入力してください。",
    !GUID.test(form.approver_group_id.trim()) && "承認者グループのオブジェクトIDを入力してください。",
    excludeIds.some((id) => !GUID.test(id)) && "除外グループのIDの形式が正しくありません。",
    !(15 <= form.default_minutes && form.default_minutes <= form.max_minutes && form.max_minutes <= limit)
      && `時間は 15 分 ≤ 既定 ≤ 最大 ≤ ${minutesLabel(limit)} にしてください。`,
  ].filter(Boolean) as string[];

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const token = await acquireStepUpToken();
      await saveJitDefinition({
        ...form, name: form.name.trim(), role_ids: roleIds, exclude_group_ids: excludeIds,
        eligible_group_id: form.eligible_group_id.trim().toLowerCase(),
        approver_group_id: form.approver_group_id.trim().toLowerCase(),
        ...(initial ? { version: initial.version } : {}),
      }, token, initial?.id);
      onSaved();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(_, d) => { if (!d.open && !busy) onClose(); }}>
      <DialogSurface className={local.surface}>
        <DialogBody>
          <DialogTitle>{initial ? "定義を編集" : "定義を作成"}</DialogTitle>
          <DialogContent className={s.form}>
            <Field label="名称" required><Input value={form.name} maxLength={120} onChange={(_, d) => set("name", d.value)} /></Field>
            <Field label="説明"><Textarea value={form.description} maxLength={1000} onChange={(_, d) => set("description", d.value)} /></Field>
            {roles.length ? (
              <div className={s.form}>
                <Label required>付与するロール</Label>
                <Caption1 className={s.note}>赤枠は特権ロールです。グローバル管理者などは慎重に選択してください。</Caption1>
                <RoleBadges roles={roles.filter((r) => form.role_ids.includes(r.id))} />
                <Input aria-label="ロールを絞り込み" placeholder="ロール名で絞り込み" value={query}
                  onChange={(_, d) => setQuery(d.value)} />
                <div className={local.roleList} role="group" aria-label="ロール一覧">
                  {visible.map((r) => (
                    <Checkbox key={r.id} checked={form.role_ids.includes(r.id)}
                      label={`${r.name}${r.privileged ? "（特権）" : ""}`}
                      onChange={(_, d) => set("role_ids", d.checked
                        ? [...form.role_ids, r.id] : form.role_ids.filter((id) => id !== r.id))} />
                  ))}
                </div>
              </div>
            ) : (
              <Field label="付与するロールの ID（1 行に 1 件）" required
                hint="ロール一覧はワーカーの起動後に同期されます。未同期の間はロール定義 ID を直接入力できます。">
                <Textarea value={manualRoles} onChange={(_, d) => setManualRoles(d.value)} />
              </Field>
            )}
            <div className={s.two}>
              <Field label="対象グループ（申請できる人）" required hint="Entra セキュリティグループのオブジェクトID">
                <Input value={form.eligible_group_id} onChange={(_, d) => set("eligible_group_id", d.value)} />
              </Field>
              <Field label="承認者グループ" required hint="このグループのメンバーが承認できます">
                <Input value={form.approver_group_id} onChange={(_, d) => set("approver_group_id", d.value)} />
              </Field>
            </div>
            <Field label="除外グループ（1 行に 1 件、最大 10 件）" hint="共通の除外グループと緊急用アカウントは常に除外されます。">
              <Textarea value={excluded} onChange={(_, d) => setExcluded(d.value)} />
            </Field>
            <div className={s.two}>
              <Field label="既定の時間（分）"><Input type="number" min={15} value={String(form.default_minutes)}
                onChange={(_, d) => set("default_minutes", Number(d.value))} /></Field>
              <Field label={`最大の時間（分、上限 ${limit}）`}><Input type="number" min={15} max={limit}
                value={String(form.max_minutes)} onChange={(_, d) => set("max_minutes", Number(d.value))} /></Field>
            </div>
            <Switch checked={form.allow_self_approval} onChange={(_, d) => set("allow_self_approval", d.checked)}
              label="自己承認を許可する（承認者グループのメンバーが自分の申請を承認できる）" />
            <Switch checked={form.revoke_sessions} onChange={(_, d) => set("revoke_sessions", d.checked)}
              label="終了時にサインインセッションを失効させる（再サインインが必要になります）" />
            <Switch checked={form.enabled} onChange={(_, d) => set("enabled", d.checked)} label="有効" />
            {initial && <Caption1 className={s.note}>保存すると、この定義の承認待ち・付与待ちの申請は取り消されます（付与中のものは継続）。</Caption1>}
            {problems.length > 0 && <MessageBar intent="warning"><MessageBarBody>{problems[0]}</MessageBarBody></MessageBar>}
            {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
          </DialogContent>
          <DialogActions>
            <Button onClick={onClose} disabled={busy}>キャンセル</Button>
            <Button appearance="primary" icon={<Key20Regular />} disabled={busy || problems.length > 0}
              onClick={() => void save()}>
              {busy ? "保存中…" : "パスキーで確認して保存"}
            </Button>
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
}

export default function DefinitionsTab({ limit, notify }: { limit: number; notify: (message: string) => void }) {
  const s = useJitStyles();
  const [data, setData] = useState<JitAdminDefinitions | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<JitAdminDefinition | null | "new">(null);

  const load = async () => {
    try {
      setData(await fetchJitDefinitions());
      setError(null);
    } catch (e) {
      setError(errorText(e));
    }
  };
  useEffect(() => { void load(); }, []);

  if (!data && !error) return <Spinner label="定義を読み込み中…" />;
  const names = data?.group_names ?? {};
  const group = (id: string) => names[id] ?? id;
  const roleMap = new Map((data?.roles ?? []).map((r) => [r.id, r]));

  return (
    <div className={s.section}>
      <div className={s.actions}>
        <Subtitle2>JIT 定義</Subtitle2>
        <Button icon={<Add20Regular />} onClick={() => setEditing("new")}>定義を作成</Button>
      </div>
      <Caption1 className={s.note}>
        定義の保存にはパスキーでの再認証が必要です。保存後、付与ワーカーが作成者と内容を検証して署名するまで申請できません。
      </Caption1>
      {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
      {data && data.definitions.length === 0 && <Body1 className={s.note}>定義はまだありません。</Body1>}
      {data && data.definitions.length > 0 && (
        <div className={s.scroll}>
          <Table aria-label="JIT 定義" size="small">
            <TableHeader>
              <TableRow>
                <TableHeaderCell>名称</TableHeaderCell>
                <TableHeaderCell>ロール</TableHeaderCell>
                <TableHeaderCell>対象 / 承認者</TableHeaderCell>
                <TableHeaderCell>時間</TableHeaderCell>
                <TableHeaderCell>状態</TableHeaderCell>
                <TableHeaderCell>更新</TableHeaderCell>
                <TableHeaderCell>操作</TableHeaderCell>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.definitions.map((d) => (
                <TableRow key={d.id}>
                  <TableCell className={s.wrap}>{d.content.name}<Caption1 className={s.note}> 版 {d.version}</Caption1></TableCell>
                  <TableCell className={s.wrap}>
                    <RoleBadges roles={d.content.role_ids.map((id) => roleMap.get(id) ?? { id, name: id, privileged: null })} />
                  </TableCell>
                  <TableCell className={s.wrap}>
                    対象: {group(d.content.eligible_group_id)}<br />承認: {group(d.content.approver_group_id)}
                    {d.content.allow_self_approval && <Badge appearance="tint" color="warning">自己承認可</Badge>}
                    {d.content.exclude_group_ids.length > 0 && <><br />除外: {d.content.exclude_group_ids.map(group).join("、")}</>}
                  </TableCell>
                  <TableCell>既定 {minutesLabel(d.content.default_minutes)}<br />最大 {minutesLabel(d.content.max_minutes)}</TableCell>
                  <TableCell>
                    <Badge appearance="tint" color={d.enabled ? "success" : "subtle"}>{d.enabled ? "有効" : "無効"}</Badge>{" "}
                    {d.attested ? <Badge appearance="tint" color="brand">検証済み</Badge>
                      : d.attest_error ? <Badge appearance="tint" color="danger" title={d.attest_error}>検証失敗</Badge>
                        : <Badge appearance="tint" color="warning">検証待ち</Badge>}
                  </TableCell>
                  <TableCell>{fmtDateTime(d.updated_at)}<Caption1 className={s.note}> {d.updated_by_name}</Caption1></TableCell>
                  <TableCell><Button size="small" onClick={() => setEditing(d)}>編集</Button></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      {editing && (
        <DefinitionDialog initial={editing === "new" ? null : editing} roles={data?.roles ?? []} limit={limit}
          onClose={() => setEditing(null)}
          onSaved={() => { setEditing(null); notify("定義を保存しました。検証の完了後に申請できます。"); void load(); }} />
      )}
    </div>
  );
}
