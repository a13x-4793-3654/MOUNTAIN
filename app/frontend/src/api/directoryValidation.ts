import {
  AttributeChange, AttributeSyntax, DirectoryAttribute, DirectoryEdit,
  DIRECTORY_MAX_BYTES, DIRECTORY_MAX_FIELD,
} from "./directory";
import { base64ToSid, isBase64 } from "./directoryValues";

export const commonAttributeLabels: Record<string, string> = {
  displayname: "表示名", givenname: "名", sn: "姓", samaccountname: "アカウント名",
  userprincipalname: "ユーザープリンシパル名 (UPN)", mail: "メール",
  telephonenumber: "電話番号", mobile: "携帯電話", department: "部署",
  title: "役職", company: "会社", description: "説明", physicaldeliveryofficename: "事業所",
};
export function commonAttributeLabel(name: string): string | undefined {
  const key = name.toLowerCase();
  return Object.prototype.hasOwnProperty.call(commonAttributeLabels, key) ? commonAttributeLabels[key] : undefined;
}
export const syntaxGuidance: Record<AttributeSyntax, string> = {
  text: "文字列。改行も 1 つの値として保存します。",
  boolean: "TRUE または FALSE（大文字）。コネクターへは true / false として送信します。",
  integer: "符号付き 32 ビット整数。10 進文字列のまま保存します。",
  large_integer: "符号付き 64 ビット整数。数値に変換せず、10 進文字列のまま保存します。",
  time: "LDAP 時刻: Generalized YYYYMMDDHHmmss.0Z（例: 20260917120000.0Z）または UTC YYMMDDHHmmssZ（例: 260917120000Z）。既存の形式を保持してください。",
  dn: "LDAP DN（例: CN=User,OU=People,DC=example,DC=test）。特殊文字は \\ でエスケープします。",
  oid: "ドット区切りの OID（例: 1.2.840.113556）または LDAP スキーマ記述名（例: user）。",
  binary: "バイナリの無損失 Base64（標準形式、改行なし）。",
  sid: "SID のバイナリ表現の無損失 Base64。コネクターの S-1-… 形式とは無損失で相互変換します。",
  security_descriptor: "セキュリティ記述子の無損失 Base64。返されたフラグ（所有者 1 / グループ 2 / DACL 4 / SACL 8）を明示して送信します。nTSecurityDescriptor は対象外の成分を保持します。カスタム属性は全置換（フラグ 15）のみです。",
  dn_binary: "B:<16 進文字数>:<16 進データ>:<DN>（例: B:4:00FF:CN=User,DC=example,DC=test）。",
  dn_string: "S:<文字数>:<文字列>:<DN>（例: S:3:abc:CN=User,DC=example,DC=test）。",
};
export function attributeReadonlyReason(attribute: DirectoryAttribute): string | null {
  if (attribute.special_action) return `${attribute.special_action} 専用操作を使用してください。汎用属性更新では変更できません。`;
  if (!Object.prototype.hasOwnProperty.call(syntaxGuidance, attribute.syntax)) return `未対応の構文 (${attribute.syntax})。表示のみです。`;
  if (!attribute.writable) return attribute.readonly_reason ||
    (attribute.name.toLowerCase() === "memberof"
      ? "グループ所属のバックリンクは直接変更できません。グループオブジェクトの管理は対象外です。"
      : "システム管理属性、スキーマまたは接続権限により読み取り専用です。");
  if ([attribute.range_lower, attribute.range_upper].some((bound) => bound != null && !Number.isSafeInteger(bound))) {
    return "スキーマの範囲制約を正確に表現できないため変更できません。コネクターのメタデータを確認してください。";
  }
  if (attribute.syntax === "security_descriptor" &&
    (!Number.isInteger(attribute.security_descriptor_flags) || !attribute.security_descriptor_flags ||
      attribute.security_descriptor_flags < 1 || attribute.security_descriptor_flags > 15)) {
    return "セキュリティ記述子の有効なフラグ (1–15) が提供されていないため変更できません。";
  }
  if (attribute.syntax === "security_descriptor" && attribute.name.toLowerCase() !== "ntsecuritydescriptor" &&
    attribute.security_descriptor_flags !== 15) {
    return "カスタムのセキュリティ記述子属性は部分更新に対応していません。全置換のフラグ 15 が提供されるまで変更できません。";
  }
  return null;
}
// Split only unescaped DN separators; escaped commas/plus signs belong to the value.
function splitDn(value: string, separator: string): string[] {
  const parts: string[] = [];
  let start = 0;
  for (let index = 0; index < value.length; index++) {
    if (value[index] === "\\") index++;
    else if (value[index] === separator) { parts.push(value.slice(start, index)); start = index + 1; }
  }
  parts.push(value.slice(start));
  return parts;
}
export function isDn(value: string): boolean {
  if (!value || /[\r\n\0]/.test(value)) return false;
  return splitDn(value, ",").every((rdn) => splitDn(rdn, "+").every((part) =>
    /^\s*(?:[A-Za-z][A-Za-z0-9-]*|[0-9]+(?:\.[0-9]+)+)=(?:\\(?:[0-9a-fA-F]{2}|[ ,+"\\<>;=#])|[^\\,+"<>;\0])+$/.test(part)));
}
function validTime(value: string): boolean {
  const utc = /^\d{12}Z$/.test(value);
  const normalized = utc ? `${Number(value.slice(0, 2)) < 50 ? "20" : "19"}${value}` : value;
  const match = /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:[.,]\d+)?(Z|[+-]\d{4})$/.exec(normalized);
  if (!match) return false;
  const [, year, month, day, hour, minute, second, zone] = match;
  const date = new Date(`${year}-${month}-${day}T${hour}:${minute}:${second}Z`);
  return Number.isFinite(date.getTime()) && date.getUTCDate() === Number(day) &&
    date.getUTCMonth() + 1 === Number(month) &&
    (zone === "Z" || (Number(zone.slice(1, 3)) <= 23 && Number(zone.slice(3)) <= 59));
}
export function validateAttribute(attribute: DirectoryAttribute, values: string[]): string | null {
  const readonly = attributeReadonlyReason(attribute);
  if (readonly) return readonly;
  if (values.length > 5000) return "1 属性の値は最大 5000 件です。";
  if (attribute.single_valued && values.length > 1) return "単一値属性に複数の値は指定できません。";
  if (attribute.required && values.length === 0) return "必須属性はクリアできません。";
  for (const value of values) {
    if (!value.length) return "空の値は保存できません。値をすべて削除すると明示的なクリア ([]) になります。";
    if (value.length > DIRECTORY_MAX_FIELD || new TextEncoder().encode(value).length > DIRECTORY_MAX_FIELD) return "1 つの値は最大 1 MiB です。";
    let size = [...value].length;
    if (attribute.syntax === "integer" || attribute.syntax === "large_integer") {
      if (!/^-?\d+$/.test(value)) return "整数を 10 進文字列で入力してください。";
      const number = BigInt(value);
      const min = attribute.syntax === "integer" ? -2147483648n : -9223372036854775808n;
      const max = attribute.syntax === "integer" ? 2147483647n : 9223372036854775807n;
      if (number < min || number > max) return "整数の表現範囲を超えています。";
      if (attribute.range_lower != null && number < BigInt(attribute.range_lower)) return `下限 ${attribute.range_lower} 未満です。`;
      if (attribute.range_upper != null && number > BigInt(attribute.range_upper)) return `上限 ${attribute.range_upper} を超えています。`;
      continue;
    }
    if (["binary", "sid", "security_descriptor"].includes(attribute.syntax)) {
      if (!isBase64(value)) return "標準 Base64（パディング付き、改行なし）を入力してください。";
      size = atob(value).length;
      if (attribute.syntax === "sid") {
        try { base64ToSid(value); }
        catch { return "Base64 の内容が有効な SID バイナリではありません。"; }
      }
    }
    if (attribute.syntax === "boolean" && !["TRUE", "FALSE"].includes(value)) return "TRUE または FALSE を入力してください。";
    if (attribute.syntax === "time" && !validTime(value)) return "有効な LDAP 時刻を入力してください。";
    if (attribute.syntax === "dn" && !isDn(value)) return "有効な DN を入力してください。";
    if (attribute.syntax === "oid") {
      const descriptor = /^[A-Za-z][A-Za-z0-9-]*$/.test(value);
      const numeric = /^[0-2]\.(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*))*$/.test(value) &&
        (value[0] === "2" || BigInt(value.split(".")[1]) <= 39n);
      if (!descriptor && !numeric) return "有効な OID または LDAP スキーマ記述名を入力してください。";
    }
    if (attribute.syntax === "dn_binary" || attribute.syntax === "dn_string") {
      const prefix = attribute.syntax === "dn_binary" ? "B" : "S";
      const match = /^([BS]):(\d+):/.exec(value);
      if (!match || match[1] !== prefix) return "DN 複合形式の接頭辞・長さを確認してください。";
      const length = Number(match[2]);
      const content = value.slice(match[0].length, match[0].length + length);
      const remaining = value.slice(match[0].length + length);
      if (!Number.isSafeInteger(length) || content.length !== length ||
        (prefix === "B" && (length % 2 !== 0 || !/^[0-9a-fA-F]*$/.test(content))) ||
        !remaining.startsWith(":") || !isDn(remaining.slice(1))) return "DN 複合形式の長さ・データ・DN を確認してください。";
    }
    if (attribute.range_lower != null && size < attribute.range_lower) return `長さの下限は ${attribute.range_lower} です。`;
    if (attribute.range_upper != null && size > attribute.range_upper) return `長さの上限は ${attribute.range_upper} です。`;
  }
  return null;
}
export function attributeChange(attribute: DirectoryAttribute, values: string[]): AttributeChange {
  return {
    name: attribute.name, values: [...values],
    ...(attribute.syntax === "security_descriptor" ? { security_descriptor_flags: attribute.security_descriptor_flags } : {}),
  };
}
export function validateEdit(edit: DirectoryEdit, version: string): string | null {
  if (version.length > 4096 || /^dv1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}$/.exec(version)?.[0] !== version) {
    return "DC・バージョンの確認情報が不正です。現在のレコードを再読み込みしてください。";
  }
  if (edit.action === "attributes") {
    if (!edit.changes.length || edit.changes.length > 200) return "変更は 1～200 属性で指定してください。";
    if (new Set(edit.changes.map((change) => change.name.toLowerCase())).size !== edit.changes.length) return "同じ属性を複数回変更できません。";
    if (edit.changes.some((change) => change.values.length > 5000 ||
      change.values.some((value) => value.length > DIRECTORY_MAX_FIELD))) return "属性の値数またはサイズが上限を超えています。";
  }
  if (edit.action === "attributes" && (edit.reason?.length ?? 0) > 2000) return "申請理由は 2000 文字以内で入力してください。";
  if (edit.action === "rename") {
    if (!edit.new_name && !edit.new_parent_dn) return "新しい名前または移動先 DN が必要です。";
    if (edit.new_name && (edit.new_name.length > 256 || !edit.new_name.trim() || /[\0\r\n]/.test(edit.new_name))) return "新しい名前は 256 文字以内の空白以外で入力してください。";
    if (edit.new_parent_dn && (edit.new_parent_dn.length > 2048 || !isDn(edit.new_parent_dn))) return "移動先は 2048 文字以内の有効な DN を入力してください。";
  }
  const { action, ...payload } = edit;
  if (new TextEncoder().encode(JSON.stringify({
    ...payload, expected_version: version, confirmed: true, operation_id: "00000000-0000-4000-8000-000000000000",
  })).length > DIRECTORY_MAX_BYTES) return "要求が 2 MiB を超えています。変更内容を減らしてください。";
  return null;
}

export function needsDirectoryApproval(attributes: DirectoryAttribute[], changes: AttributeChange[]): boolean {
  return changes.some((change) => attributes.some((attribute) =>
    attribute.name.toLowerCase() === change.name.toLowerCase() && attribute.syntax === "security_descriptor"));
}

export function validateOwnPassword(current: string, next: string, confirmation: string): string | null {
  if (!current || !next || !confirmation) return "現在のパスワードと新しいパスワードを 2 回入力してください。";
  if ([current, next, confirmation].some((value) => [...value].length > 256)) return "パスワードは 256 文字以内で入力してください。";
  if (next !== confirmation) return "新しいパスワードが一致しません。空白・大文字小文字もそのまま照合します。";
  return null;
}
