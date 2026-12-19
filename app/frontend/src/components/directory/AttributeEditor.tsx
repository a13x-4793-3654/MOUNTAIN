import { useEffect, useMemo, useState } from "react";
import {
  Badge, Button, Checkbox, Dialog, DialogActions, DialogBody, DialogContent,
  DialogSurface, DialogTitle, Field, Input, MessageBar, MessageBarBody, Textarea,
} from "@fluentui/react-components";
import { AttributeChange, DirectoryAttribute, DirectoryEdit, DIRECTORY_MAX_FIELD, UserDetail } from "../../api/directory";
import {
  attributeChange, attributeReadonlyReason, commonAttributeLabel, syntaxGuidance,
  needsDirectoryApproval, validateAttribute, validateEdit,
} from "../../api/directoryValidation";
import { useDirectoryStyles } from "./DirectoryStyles";

export function AttributeEditor({ user, disabled, onSubmit }: {
  user: UserDetail; disabled: boolean; onSubmit: (edit: DirectoryEdit) => void;
}) {
  const s = useDirectoryStyles();
  const [drafts, setDrafts] = useState<Map<string, string[]>>(() => new Map());
  const [query, setQuery] = useState("");
  const [review, setReview] = useState<AttributeChange[] | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [reason, setReason] = useState("");
  useEffect(() => {
    if (disabled) { setDrafts(new Map()); setReview(null); setConfirmed(false); setReason(""); }
  }, [disabled]);
  const changes = useMemo(() => user.attributes.flatMap((attribute) => {
    const values = drafts.get(attribute.name);
    return values === undefined ? [] : [attributeChange(attribute, values)];
  }), [drafts, user]);
  const errors = changes.flatMap((change) => {
    const attribute = user.attributes.find((item) => item.name === change.name);
    const error = attribute && validateAttribute(attribute, change.values);
    return error ? [`${change.name}: ${error}`] : [];
  });
  const approvalRequired = needsDirectoryApproval(user.attributes, changes);
  const containsSecret = changes.some((change) => user.attributes.some((attribute) =>
    attribute.name === change.name && attribute.value_state === "write_only"));
  const requestError = approvalRequired && containsSecret ? "書き込み専用属性は承認申請に含められません。別の変更として確認してください。"
    : changes.length ? validateEdit({ action: "attributes", changes, reason }, user.version) : null;
  const filtered = user.attributes.filter((attribute) =>
    `${attribute.name} ${commonAttributeLabel(attribute.name) ?? ""} ${attribute.syntax} ${attribute.readonly_reason ?? ""}`
      .toLowerCase().includes(query.toLowerCase()));
  const common = filtered.filter((attribute) => commonAttributeLabel(attribute.name));
  const advanced = filtered.filter((attribute) => !commonAttributeLabel(attribute.name));
  const cancelReview = () => { setReview(null); setConfirmed(false); setReason(""); };
  const renderAttribute = (attribute: DirectoryAttribute) => <AttributeField key={attribute.name} attribute={attribute}
    draft={drafts.get(attribute.name)} disabled={disabled}
    onChange={(values) => {
      setDrafts((current) => new Map(current).set(attribute.name, values));
    }} onUndo={() => setDrafts((current) => {
      const next = new Map(current);
      next.delete(attribute.name);
      return next;
    })} />;
  return (
    <section className={s.card} aria-label="ユーザー属性">
      <h2 className={s.heading}>ユーザー属性</h2>
      <p className={s.muted}>
        Windows コネクターが返した全 {user.attributes.length} 属性を表示します。読み取り専用属性も省略しません。
        値をすべて削除すると明示的なクリア ([]) です。グループオブジェクトの管理は対象外です。
      </p>
      <Field label="属性を検索（名前・日本語ラベル・構文）">
        <Input value={query} maxLength={100} onChange={(_, data) => setQuery(data.value)} />
      </Field>
      <p className={s.muted}>{filtered.length} / {user.attributes.length} 属性を表示・変更 {changes.length} / 200 属性</p>
      {common.length > 0 && <><h3 className={s.subheading}>よく使う属性</h3><div className={s.grid}>{common.map(renderAttribute)}</div></>}
      <h3 className={s.subheading}>詳細属性（スキーマ）</h3>
      <div className={s.stack}>{advanced.map(renderAttribute)}</div>
      {!filtered.length && <p>一致する属性はありません。検索条件を変更してください。</p>}
      {(errors.length > 0 || requestError) && <MessageBar intent="error" role="alert"><MessageBarBody>
        {errors.slice(0, 5).join(" / ")} {requestError}
      </MessageBarBody></MessageBar>}
      <div className={s.row}>
        <Button appearance="primary" disabled={disabled || !changes.length || errors.length > 0 || !!requestError}
          onClick={() => { setReview(changes); setConfirmed(false); }}>属性の変更内容を確認</Button>
        <Button disabled={disabled || !changes.length} onClick={() => setDrafts(new Map())}>属性の編集を破棄</Button>
      </div>
      <Dialog open={review !== null} onOpenChange={(_, data) => { if (!data.open) cancelReview(); }}>
        <DialogSurface className={s.dialog}>
          <DialogBody>
            <DialogTitle>{approvalRequired ? "セキュリティ属性を含む変更申請の確認" : "属性変更の確認"}</DialogTitle>
            <DialogContent className={s.stack}>
              <p>対象: {user.account_name} / {user.dn}</p>
              <p>GUID: {user.id} / 取得元 DC: {user.domain_controller || "未報告"}</p>
              {review?.map((change) => {
                const attribute = user.attributes.find((item) => item.name === change.name);
                return <div key={change.name} className={s.attribute}>
                  <strong>{commonAttributeLabel(change.name)} {change.name}</strong>
                  {attribute?.value_state === "write_only" ? <p>書き込み専用の値は表示しません（新しい値 {change.values.length} 件）。</p> : <>
                    <p>現在: {attribute?.values.length ? "" : "未設定"}</p>
                    <ul>{attribute?.values.map((value, index) => <li className={s.value} key={index}>{value}</li>)}</ul>
                    <p>変更後: {change.values.length ? `${change.values.length} 件` : "全値をクリア ([])"} </p>
                    <ul>{change.values.map((value, index) => <li className={s.value} key={index}>{value}</li>)}</ul>
                  </>}
                  {change.security_descriptor_flags != null && <p>security_descriptor_flags: {change.security_descriptor_flags}</p>}
                </div>;
              })}
              <p>接続先 DC への保存・他の DC への複製・Entra ID への同期は別の処理です。反映時刻は保証されません。</p>
              {approvalRequired && <>
                <MessageBar intent="warning"><MessageBarBody>セキュリティ記述子を含むため、この変更一式を承認申請として保存します。
                  申請時には AD を変更しません。MOUNTAIN 管理者による最新 DC での確認と承認・実行が必要です。自己承認も許可されています。</MessageBarBody></MessageBar>
                <Field label="申請理由（任意・2000 文字以内）"><Textarea value={reason} maxLength={2000}
                  onChange={(_, data) => { setReason(data.value); setConfirmed(false); }} /></Field>
              </>}
              <Checkbox label="対象・変更内容・クリアする値を確認しました" checked={confirmed}
                onChange={(_, data) => setConfirmed(data.checked === true)} />
            </DialogContent>
            <DialogActions>
              <Button onClick={cancelReview}>編集に戻る</Button>
              <Button appearance="primary" disabled={!confirmed || disabled || !!requestError} onClick={() => {
                if (!review || !confirmed || disabled || requestError) return;
                const selected = review;
                const requestReason = reason;
                setDrafts(new Map());
                cancelReview();
                onSubmit({ action: "attributes", changes: selected, ...(approvalRequired && requestReason ? { reason: requestReason } : {}) });
              }}>{approvalRequired ? "確認して変更を申請" : "確認して AD に保存"}</Button>
            </DialogActions>
          </DialogBody>
        </DialogSurface>
      </Dialog>
    </section>
  );
}

function AttributeField({ attribute, draft, disabled, onChange, onUndo }: {
  attribute: DirectoryAttribute; draft?: string[]; disabled: boolean;
  onChange: (values: string[]) => void; onUndo: () => void;
}) {
  const s = useDirectoryStyles();
  const reason = attributeReadonlyReason(attribute);
  const secret = attribute.value_state === "write_only";
  const values = draft ?? (secret ? [] : attribute.values);
  const [expanded, setExpanded] = useState(10);
  const label = commonAttributeLabel(attribute.name);
  const validation = draft === undefined ? null : validateAttribute(attribute, draft);
  return (
    <section className={`${s.stack} ${s.attribute}`} aria-label={`属性 ${attribute.name}`}>
      <div className={s.row}>
        <strong>{label ? `${label} (${attribute.name})` : attribute.name}</strong>
        <Badge appearance="tint" color={reason ? "subtle" : "brand"}>{reason ? "読み取り専用" : "編集可能"}</Badge>
        {draft !== undefined && <Badge color="warning">変更あり</Badge>}
      </div>
      <p className={s.muted}>{attribute.syntax} / {attribute.single_valued ? "単一値" : "複数値"} / {attribute.required ? "必須" : "任意"}
        {attribute.range_lower != null && ` / 下限: ${attribute.range_lower}`}
        {attribute.range_upper != null && ` / 上限: ${attribute.range_upper}`}
      </p>
      <p className={s.muted}>{Object.prototype.hasOwnProperty.call(syntaxGuidance, attribute.syntax)
        ? syntaxGuidance[attribute.syntax] : "未対応の構文です。値は変更できません。"}</p>
      {attribute.security_descriptor_flags != null && <p className={s.muted}>
        security_descriptor_flags: {attribute.security_descriptor_flags}（このフラグを送信）
      </p>}
      {reason && <p>{reason}</p>}
      {attribute.writable && attribute.readonly_reason && <p>{attribute.readonly_reason}</p>}
      {secret && <p>書き込み専用。現在の値は取得・表示しません。</p>}
      {!values.length && <p>{draft !== undefined ? "全値をクリア ([]) する変更" : secret ? "新しい値は未入力" : "未設定"}</p>}
      {values.slice(0, expanded).map((value, index) => reason ? (
        <p className={s.value} key={index}>{value}</p>
      ) : (
        <div className={s.stack} key={index}>
          <Field label={`${attribute.name} 値 ${index + 1}${["binary", "sid", "security_descriptor"].includes(attribute.syntax) ? " (Base64)" : ""}`}>
            {secret ? <Input type="password" autoComplete="new-password" value={value}
              maxLength={DIRECTORY_MAX_FIELD} disabled={disabled}
              onChange={(_, data) => onChange(values.map((item, at) => at === index ? data.value : item))} />
              : <Textarea value={value} maxLength={DIRECTORY_MAX_FIELD} disabled={disabled} resize="vertical"
                onChange={(_, data) => onChange(values.map((item, at) => at === index ? data.value : item))} />}
          </Field>
          <Button disabled={disabled} onClick={() => onChange(values.filter((_, at) => at !== index))}
            aria-label={`${attribute.name} 値 ${index + 1} を削除`}>この値を削除</Button>
        </div>
      ))}
      {values.length > expanded && <Button onClick={() => setExpanded((count) => count + 50)}>
        {attribute.name} の値をさらに表示（残り {values.length - expanded} 件）
      </Button>}
      {!reason && <div className={s.row}>
        <Button disabled={disabled || (attribute.single_valued && values.length >= 1) || values.length >= 5000}
          onClick={() => { onChange([...values, ""]); setExpanded(values.length + 1); }}
          aria-label={`${attribute.name} に値を追加`}>値を追加</Button>
        <Button disabled={disabled || attribute.required || !values.length} onClick={() => onChange([])}
          aria-label={`${attribute.name} をクリア`}>全値をクリア</Button>
        {draft !== undefined && <Button disabled={disabled} onClick={onUndo} aria-label={`${attribute.name} の編集を戻す`}>編集を戻す</Button>}
      </div>}
      {validation && <p role="alert">{validation}</p>}
    </section>
  );
}
