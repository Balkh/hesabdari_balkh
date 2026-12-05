import type { DraftDomain } from "../services/draftApi";
import type { Language } from "../i18n/translations";

export const MAX_DRAFT_LINES = 100;
const common = ["currency", "rate", "rate_date"] as const;
const purchase = ["supplier", "purchase_date", "warehouse", "delivery_mode", "description", "discount", "freight"] as const;
const sale = ["customer", "sale_date", "channel", "payment_mode"] as const;
const commonLine = ["product", "quantity", "unit_price"] as const;
const purchaseLine = ["measured_weight_kg"] as const;
const saleLine = ["unit", "discount"] as const;

export type HeaderField = typeof common[number] | typeof purchase[number] | typeof sale[number];
export type LineField = typeof commonLine[number] | typeof purchaseLine[number] | typeof saleLine[number];
type Fields<T extends string> = Partial<Record<T, string>>;
export type DraftLine = { key: number; id?: number; fields: Fields<LineField> };
export type DraftValues = { header: Fields<HeaderField>; lines: DraftLine[] };
type Scalar = number | string | null;
type LinePayload = Partial<Record<LineField | "id", Scalar>>;
type DraftPayload = Partial<Record<HeaderField, Scalar>> & { lines: LinePayload[] };

const headers = (domain: DraftDomain) => [...common, ...(domain === "purchases" ? purchase : sale)];
const lineFields = (domain: DraftDomain) => [...commonLine, ...(domain === "purchases" ? purchaseLine : saleLine)];
const ids = new Set(["supplier", "customer", "warehouse", "product", "unit", "quantity"]);
const scales: Partial<Record<HeaderField | LineField, number>> = {
  rate: 4, unit_price: 4, measured_weight_kg: 4, discount: 2, freight: 2,
};

export function readDraftValues(domain: DraftDomain, raw: Record<string, unknown>): DraftValues {
  function readField(value: unknown): string | undefined {
    if (typeof value === "string") return value;
    if (typeof value === "number" && Number.isSafeInteger(value) && value > 0) return String(value);
    if (value === undefined || value === null) return undefined;
    throw new Error("Invalid draft field");
  }
  const header: Fields<HeaderField> = {};
  for (const field of headers(domain)) header[field] = readField(raw[field]);
  const rows = raw.lines === undefined ? [] : raw.lines;
  if (!Array.isArray(rows) || rows.length > MAX_DRAFT_LINES) throw new Error("Invalid draft lines");
  const lines = rows.map((row, index): DraftLine => {
    if (!row || typeof row !== "object" || Array.isArray(row)) throw new Error("Invalid draft line");
    const fields: Fields<LineField> = {};
    for (const field of lineFields(domain)) fields[field] = readField(row[field]);
    const id = typeof row.id === "number" && Number.isSafeInteger(row.id) && row.id > 0 ? row.id : undefined;
    return { key: index + 1, fields, id };
  });
  return { header, lines };
}

export function normalizeDraftDigits(value: string) {
  return value.replace(/[۰-۹]/g, digit => String("۰۱۲۳۴۵۶۷۸۹".indexOf(digit)))
    .replace(/[٠-٩]/g, digit => String("٠١٢٣٤٥٦٧٨٩".indexOf(digit))).replace(/٫/g, ".");
}

function parseFields<T extends HeaderField | LineField>(keys: readonly T[], fields: Fields<T>): Partial<Record<T, Scalar>> | null {
  const values: Partial<Record<T, Scalar>> = {};
  for (const field of keys) {
    const entered = fields[field]?.trim();
    if (!entered) continue;
    if (ids.has(field)) {
      const value = normalizeDraftDigits(entered);
      const number = Number(value);
      if (!/^[1-9][0-9]*$/.test(value) || !Number.isSafeInteger(number) ||
          (field === "quantity" && number > 2 ** 31 - 1)) return null;
      values[field] = number;
      continue;
    }
    const scale = scales[field];
    if (scale !== undefined) {
      const value = normalizeDraftDigits(entered);
      const matched = /^([0-9]+)(?:\.([0-9]+))?$/.exec(value);
      if (!matched || matched[1].length > 20 - scale || (matched[2]?.length ?? 0) > scale) return null;
      values[field] = value;
      continue;
    }
    if (field.endsWith("_date") && !/^\d{4}-\d{2}-\d{2}$/.test(entered)) return null;
    values[field] = entered;
  }
  return values;
}

export function draftPayload(domain: DraftDomain, values: DraftValues, retainIds = false): DraftPayload | null {
  const header = parseFields(headers(domain), values.header);
  if (!header || values.lines.length > MAX_DRAFT_LINES) return null;
  const lines: LinePayload[] = [];
  for (const line of values.lines) {
    const fields = parseFields(lineFields(domain), line.fields);
    if (fields === null) return null;
    if (Object.keys(fields).length || (retainIds && line.id !== undefined)) {
      lines.push(retainIds && line.id !== undefined ? { ...fields, id: line.id } : fields);
    }
  }
  return { ...header, lines };
}

export function draftIsComplete(domain: DraftDomain, payload: DraftPayload): boolean {
  const head: HeaderField[] = domain === "purchases"
    ? ["supplier", "purchase_date", "warehouse", "currency"]
    : ["customer", "sale_date", "currency", "channel", "payment_mode"];
  return head.every(field => payload[field] !== undefined) && payload.lines.length > 0 &&
    payload.lines.every(line => line.product && line.quantity && line.unit_price !== undefined &&
      (domain === "purchases" || line.unit));
}

export function draftChanges(domain: DraftDomain, before: DraftPayload, after: DraftPayload) {
  const changes: Record<string, unknown> = {};
  const clearable: Partial<Record<HeaderField, Scalar>> = {
    description: "", rate: null, rate_date: null, freight: "0.00", discount: "0.00",
  };
  for (const field of headers(domain)) {
    if (after[field] !== before[field] && (after[field] !== undefined || field in clearable)) {
      changes[field] = after[field] ?? clearable[field];
    }
  }
  if (JSON.stringify(before.lines) !== JSON.stringify(after.lines)) {
    changes.lines = after.lines;
    if (domain === "sales") {
      const retained = new Set(after.lines.map(line => line.id));
      const removed = before.lines.flatMap(line => typeof line.id === "number" && !retained.has(line.id) ? [{ id: line.id }] : []);
      if (removed.length) changes.removed_lines = removed;
    }
  }
  return changes;
}

const jalaliDate = new Intl.DateTimeFormat("fa-AF-u-ca-persian", {
  timeZone: "UTC", year: "numeric", month: "2-digit", day: "2-digit",
});

export function displayDraftDate(value: string, language: Language): string {
  const day = value.slice(0, 10);
  if (language === "en" || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return day;
  const utc = new Date(day + "T00:00:00Z");
  return Number.isNaN(utc.getTime()) ? day : jalaliDate.format(utc);
}
