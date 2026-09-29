import { Badge, makeStyles, tokens } from "@fluentui/react-components";
import type { JitRequest, JitRole, JitStatus } from "../../api/jit";

export const useJitStyles = makeStyles({
  section: { display: "grid", rowGap: "10px", minWidth: 0 },
  cards: { display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))", gap: "12px" },
  card: {
    padding: "14px", border: `1px solid ${tokens.colorNeutralStroke2}`, borderRadius: tokens.borderRadiusMedium,
    backgroundColor: tokens.colorNeutralBackground1, display: "grid", rowGap: "8px", alignContent: "start",
  },
  row: { display: "flex", flexWrap: "wrap", gap: "6px", alignItems: "center" },
  actions: { display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "center" },
  scroll: { overflowX: "auto" },
  wrap: { overflowWrap: "anywhere", minWidth: "120px", maxWidth: "360px" },
  note: { color: tokens.colorNeutralForeground3 },
  form: { display: "grid", rowGap: "12px" },
  two: { display: "grid", gridTemplateColumns: "1fr 1fr", gap: "12px" },
  mono: { fontFamily: tokens.fontFamilyMonospace, fontSize: tokens.fontSizeBase200, overflowWrap: "anywhere" },
});

export const statusLabels: Record<JitStatus, string> = {
  pending: "承認待ち", approved: "承認済み（付与待ち）", activating: "付与処理中", active: "有効",
  ended: "終了", rejected: "却下", cancelled: "取り消し", expired: "承認期限切れ", failed: "付与失敗",
};

const statusColors: Record<JitStatus, "brand" | "success" | "warning" | "danger" | "informative" | "subtle"> = {
  pending: "warning", approved: "brand", activating: "brand", active: "success", ended: "subtle",
  rejected: "danger", cancelled: "subtle", expired: "subtle", failed: "danger",
};

export const endReasonLabels: Record<string, string> = {
  expired: "期限到来", returned: "早期終了", revoked: "管理者による取り消し",
  removed_externally: "JIT 以外で削除",
};

const failureLabels: Record<string, string> = {
  already_assigned: "既に同じロールが割り当て済み",
  requester_not_eligible: "申請者が対象グループから外れた",
  requester_excluded: "申請者が除外グループに所属",
  requester_invalid: "申請者アカウントが無効",
  approver_not_allowed: "承認者が承認者グループから外れた",
  evidence_expired: "再認証から時間が経ちすぎた",
  evidence_before_policy: "再認証ポリシーの確認前に行われた操作",
  recent_authentication_change: "直近にパスキー・TAP などの認証方法が追加された（要確認）",
  definition_changed: "定義が変更された",
  definition_disabled: "定義が無効化された",
  activation_interrupted: "付与処理が中断された",
  outcome_unknown: "付与結果を確認できない（要確認）",
};

export function failureLabel(code: string | null): string {
  if (!code) return "";
  return failureLabels[code] ? `${failureLabels[code]}（${code}）` : code;
}

export function StatusBadge({ request }: { request: JitRequest }) {
  const ending = request.end_requested_at && ["approved", "activating", "active"].includes(request.status);
  return (
    <Badge appearance="tint" color={ending ? "warning" : statusColors[request.status]}>
      {ending ? "終了処理中" : statusLabels[request.status]}
    </Badge>
  );
}

export function RoleBadges({ roles }: { roles: JitRole[] }) {
  const s = useJitStyles();
  return (
    <span className={s.row}>
      {roles.map((r) => (
        <Badge key={r.id} appearance="outline" color={r.privileged ? "danger" : "informative"} title={r.id}>
          {r.name}
        </Badge>
      ))}
    </span>
  );
}

export function minutesLabel(minutes: number): string {
  if (minutes % 60 === 0) return `${minutes / 60} 時間`;
  if (minutes > 60) return `${Math.floor(minutes / 60)} 時間 ${minutes % 60} 分`;
  return `${minutes} 分`;
}

export function remaining(expires: string | null, now: number): string {
  if (!expires) return "—";
  const left = new Date(expires).getTime() - now;
  return left <= 0 ? "終了処理待ち" : `残り ${minutesLabel(Math.ceil(left / 60000))}`;
}

export function durationOptions(min: number, max: number): number[] {
  const base = [15, 30, 60, 90, 120, 180, 240, 360, 480, 720, 1440];
  const values = base.filter((m) => m >= min && m <= max);
  if (!values.includes(max)) values.push(max);
  return values;
}

export function errorText(e: unknown): string {
  return e instanceof Error ? e.message : "処理できませんでした。";
}
