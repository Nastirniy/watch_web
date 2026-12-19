import type { AuditCategory, AuditEventCode, FieldErrorCode, ProblemCode } from "../api/client";

/** The resource part of an audit event code: "user" of "user.login" */
type AuditResource = AuditEventCode extends infer C ? (C extends `${infer R}.${string}` ? R : never) : never;

/**
 * Translations of the audit events, nested like the code: "user.login" is events.user.login. A dot is the key
 * separator of most i18n libraries (i18next), so a flat key "user.login" would never be found.
 */
export type AuditEventMessages = {
  [R in AuditResource]: { [C in AuditEventCode as C extends `${R}.${infer A}` ? A : never]: string };
};

/**
 * Translations of the API errors, typed by the generated schema. A locale written as
 *
 *   export default { problems: { ... }, field_errors: { ... }, audit: { ... } } satisfies Messages;
 *
 * fails `tsc` on every code it misses and on every code the API no longer has. Placeholders `{param}` are
 * the members of the problem body (see the component schema of the code). pydantic's own field codes
 * (missing, string_too_short, ...) are optional: without a translation the body's English `detail` is shown.
 */
export type Messages = {
  problems: Record<ProblemCode, string>;
  field_errors: Record<FieldErrorCode, string>;
  builtin_field_errors?: Record<string, string>;
  /**
   * Errors the API did not answer (no application/problem+json: nginx, a proxy) and requests that got no answer.
   * Placeholders: {status}, {request_id}. by_status overrides http_error for a status (413, 502, 503, 504, ...).
   */
  infrastructure: {
    http_error: string;
    network_error: string;
    by_status?: Partial<Record<number, string>>;
  };
  /**
   * The audit log page (API.md, "Audit log"); `auditText()` in api/client.ts reads these keys.
   * events: one message per event code. Placeholders `{param}` are the entry's `params`
   * (`<CamelCode>AuditParams` in the schema); use only the required ones, an optional param may be absent.
   * categories: the names of the audit categories (filters, the settings page).
   * param_values: translations of params whose values come from a fixed list, by param name and value
   * (API.md lists them); optional, and a value may be missing: the value is then shown as it is.
   */
  audit: {
    events: AuditEventMessages;
    categories: Record<AuditCategory, string>;
    param_values?: Partial<Record<string, Record<string, string>>>;
  };
};
