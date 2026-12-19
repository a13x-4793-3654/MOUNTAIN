import { DirectoryApiError, DirectoryAttribute, DirectoryEdit, UserDetail } from "./directory";

export function isBase64(value: string): boolean {
  if (!/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(value)) return false;
  try { return btoa(atob(value)) === value; } catch { return false; }
}
function sidError(): DirectoryApiError {
  return new DirectoryApiError("有効な SID のバイナリ表現を標準 Base64 で入力してください。", 422);
}
export function sidToBase64(value: string): string {
  const match = /^S-1-(\d+|0x[0-9a-fA-F]{1,12})((?:-\d+){0,15})$/.exec(value);
  if (!match) throw sidError();
  let authority = BigInt(match[1]);
  const subAuthorities = match[2] ? match[2].slice(1).split("-").map((part) => BigInt(part)) : [];
  if (authority > 0xffffffffffffn || subAuthorities.some((part) => part > 0xffffffffn)) throw sidError();
  const bytes = new Uint8Array(8 + subAuthorities.length * 4);
  bytes[0] = 1;
  bytes[1] = subAuthorities.length;
  // SID authority is big-endian; its 32-bit subauthorities are little-endian.
  for (let index = 7; index >= 2; index--) { bytes[index] = Number(authority & 255n); authority >>= 8n; }
  const view = new DataView(bytes.buffer);
  subAuthorities.forEach((part, index) => view.setUint32(8 + index * 4, Number(part), true));
  return btoa(String.fromCharCode(...bytes));
}
export function base64ToSid(value: string): string {
  if (!isBase64(value)) throw sidError();
  const bytes = Uint8Array.from(atob(value), (character) => character.charCodeAt(0));
  if (bytes.length < 8 || bytes[0] !== 1 || bytes[1] > 15 || bytes.length !== 8 + bytes[1] * 4) throw sidError();
  let authority = 0n;
  for (let index = 2; index < 8; index++) authority = (authority << 8n) | BigInt(bytes[index]);
  const authorityText = authority > 0xffffffffn ? `0x${authority.toString(16).padStart(12, "0")}` : authority.toString();
  const view = new DataView(bytes.buffer);
  const parts = Array.from({ length: bytes[1] }, (_, index) => view.getUint32(8 + index * 4, true).toString());
  return `S-1-${authorityText}${parts.length ? `-${parts.join("-")}` : ""}`;
}

/** Only the editor uses Base64 SIDs and uppercase booleans; API DTOs remain unchanged. */
export function directoryUserForEditor(user: UserDetail): UserDetail {
  return { ...user, attributes: user.attributes.map((attribute) => {
    if (attribute.value_state === "write_only") return { ...attribute, values: [] };
    if (attribute.syntax === "sid") {
      try { return { ...attribute, values: attribute.values.map(sidToBase64) }; }
      catch (error) {
        if (!(error instanceof DirectoryApiError)) throw error;
        throw new DirectoryApiError(`${attribute.name}: コネクターの SID を無損失で表示できません。形式を確認してください。`, 502);
      }
    }
    if (attribute.syntax === "boolean") return { ...attribute, values: attribute.values.map((value) => value.toUpperCase()) };
    return attribute;
  }) };
}
export function directoryEditForConnector(attributes: DirectoryAttribute[], edit: DirectoryEdit): DirectoryEdit {
  if (edit.action !== "attributes") return edit;
  return { ...edit, changes: edit.changes.map((change) => {
    const attribute = attributes.find((item) => item.name === change.name);
    if (!attribute) throw new DirectoryApiError("スキーマにない属性は変更できません。", 422);
    if (attribute.syntax === "sid") return { ...change, values: change.values.map(base64ToSid) };
    if (attribute.syntax === "boolean") return { ...change, values: change.values.map((value) => value.toLowerCase()) };
    return change;
  }) };
}
