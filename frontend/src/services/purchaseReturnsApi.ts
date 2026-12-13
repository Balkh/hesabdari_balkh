import { invalidResponse, positiveId, post, request, responseRecord } from "./api";

type ProductLabel = { product_code: string; product_name: string; product_name_fa: string };
type ReturnSource = ProductLabel & {
  id: number; reference: string; received_quantity: number; remaining_quantity: number; warehouse_quantity: number;
};
type Reversal = {
  reason: string; reversed_at: string; reversed_by: string | null;
  journal_number?: string; claim_journal_number?: string;
};
type ReturnRecord = ProductLabel & {
  id: number; document_number: string; status: "POSTED" | "REVERSED"; return_date: string;
  quantity: number; amount: string; reason: string; source_reference: string; journal_number?: string;
  can_reverse: boolean; refund_blocks_reversal: boolean; can_view_refunds: boolean; reversal?: Reversal;
};
type RefundRecord = {
  id: number; document_number: string; status: "POSTED" | "REVERSED"; refund_date: string; reason: string;
  claim_amount: string; claim_currency: string; refund_amount: string; refund_currency: string;
  agreed_rate: string; rate_direction: string;
  journal_number?: string; claim_journal_number?: string; can_reverse: boolean; reversal?: Reversal;
};
export type PurchaseRefundEntry = {
  claim_currency: string; base_currency: string | null; remaining_claim: string;
  return_date: string; currencies: string[];
};
export type PurchaseRefundInput = {
  refund_date: string; refund_currency: string; claim_amount: string; rate?: string; reason: string;
};
export type PurchaseRefunds = { results: RefundRecord[]; count: number; entry: PurchaseRefundEntry | null };
export type PurchaseReturnInput = { source_movement_id: number; quantity: number; return_date: string; reason: string };
export type PurchaseReturns = { canCreate: boolean; sources: ReturnSource[]; results: ReturnRecord[]; count: number };
export const purchaseReturnPageSize = 10;

function returnsPath(id: number) {
  if (!positiveId(id)) invalidResponse();
  return `/purchases/posted/${id}/returns/`;
}

function productLabel(row: Record<string, unknown>): ProductLabel {
  const { product_code, product_name, product_name_fa } = row;
  if (typeof product_code !== "string" || typeof product_name !== "string" || typeof product_name_fa !== "string") invalidResponse();
  return { product_code, product_name, product_name_fa };
}

function quantity(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function parseReversal(value: unknown, status: string): Reversal | undefined {
  if (value === undefined) return;
  const { reason, reversed_at, reversed_by, journal_number, claim_journal_number } = responseRecord(value);
  if (status !== "REVERSED" || typeof reason !== "string" || typeof reversed_at !== "string" ||
      !Number.isFinite(Date.parse(reversed_at)) || !(reversed_by === null || typeof reversed_by === "string") ||
      (journal_number !== undefined && typeof journal_number !== "string") ||
      (claim_journal_number !== undefined && typeof claim_journal_number !== "string")) invalidResponse();
  return { reason, reversed_at, reversed_by, journal_number, claim_journal_number };
}

function returnPath(purchaseId: number, returnId: number) {
  if (!positiveId(returnId)) invalidResponse();
  return `${returnsPath(purchaseId)}${returnId}/`;
}

export async function getPurchaseReturns(id: number, page: number, signal: AbortSignal): Promise<PurchaseReturns> {
  const data = responseRecord(await request(`${returnsPath(id)}?page=${page}&page_size=${purchaseReturnPageSize}`, { signal }));
  const history = responseRecord(data.history);
  if (typeof data.can_create !== "boolean" || !Array.isArray(data.sources) ||
      (!data.can_create && data.sources.length) || history.page !== page || history.page_size !== purchaseReturnPageSize ||
      !quantity(history.count) || !Array.isArray(history.results) || history.results.length > Math.min(history.count, purchaseReturnPageSize)) {
    invalidResponse();
  }
  const sources = data.sources.map((value): ReturnSource => {
    const row = responseRecord(value);
    const { id, reference, received_quantity, remaining_quantity, warehouse_quantity } = row;
    if (!positiveId(id) || typeof reference !== "string" || !positiveId(received_quantity) ||
        !quantity(remaining_quantity) || remaining_quantity > received_quantity || !quantity(warehouse_quantity)) invalidResponse();
    return { ...productLabel(row), id, reference, received_quantity, remaining_quantity, warehouse_quantity };
  });
  const results = history.results.map((value): ReturnRecord => {
    const row = responseRecord(value);
    const { id, document_number, status, return_date, quantity, amount, reason, source_reference, journal_number } = row;
    const { can_reverse, refund_blocks_reversal, can_view_refunds } = row;
    if (!positiveId(id) || typeof document_number !== "string" || (status !== "POSTED" && status !== "REVERSED") ||
        typeof return_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(return_date) || !positiveId(quantity) ||
        typeof amount !== "string" || !/^\d{1,18}\.\d{2}$/.test(amount) || typeof reason !== "string" ||
        typeof source_reference !== "string" || (journal_number !== undefined && typeof journal_number !== "string") ||
        typeof can_reverse !== "boolean" || typeof refund_blocks_reversal !== "boolean" || typeof can_view_refunds !== "boolean" ||
        (can_reverse && refund_blocks_reversal) || (status !== "POSTED" && (can_reverse || refund_blocks_reversal))) invalidResponse();
    return { ...productLabel(row), id, document_number, status, return_date, quantity, amount, reason, source_reference, journal_number,
      can_reverse, refund_blocks_reversal, can_view_refunds, reversal: parseReversal(row.reversal, status) };
  });
  return { canCreate: data.can_create, sources, results, count: history.count };
}

export async function postPurchaseReturn(id: number, payload: PurchaseReturnInput, key: string, signal: AbortSignal) {
  const reply = responseRecord(await post(returnsPath(id), payload, signal, "POST", key));
  if (!positiveId(reply.id)) invalidResponse();
}

export async function reversePurchaseReturn(purchaseId: number, returnId: number, reason: string, key: string, signal: AbortSignal) {
  const reply = responseRecord(await post(returnPath(purchaseId, returnId) + "reverse/", { reason }, signal, "POST", key));
  if (reply.id !== returnId) invalidResponse();
}

function money(value: unknown): value is string {
  return typeof value === "string" && /^\d{1,18}\.\d{2}$/.test(value);
}

function parseRefundEntry(value: unknown): PurchaseRefundEntry | null {
  if (value === null) return null;
  const { claim_currency, base_currency, remaining_claim, return_date, currencies } = responseRecord(value);
  const code = (value: unknown): value is string => typeof value === "string" && value.length === 3;
  if (!code(claim_currency) || !(base_currency === null || code(base_currency)) || !money(remaining_claim) ||
      typeof return_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(return_date) ||
      !Array.isArray(currencies) || !currencies.every(code)) invalidResponse();
  return { claim_currency, base_currency, remaining_claim, return_date, currencies };
}

export async function getPurchaseRefunds(purchaseId: number, returnId: number, page: number, signal: AbortSignal): Promise<PurchaseRefunds> {
  const path = `${returnPath(purchaseId, returnId)}refunds/?page=${page}&page_size=${purchaseReturnPageSize}`;
  const data = responseRecord(await request(path, { signal }));
  if (data.page !== page || data.page_size !== purchaseReturnPageSize || !quantity(data.count) ||
      !Array.isArray(data.results) || data.results.length > Math.min(data.count, purchaseReturnPageSize)) invalidResponse();
  const results = data.results.map((value): RefundRecord => {
    const row = responseRecord(value);
    const { id, document_number, status, refund_date, reason, claim_amount, claim_currency, refund_amount, refund_currency,
      agreed_rate, rate_direction, can_reverse, journal_number, claim_journal_number } = row;
    if (!positiveId(id) || typeof document_number !== "string" || (status !== "POSTED" && status !== "REVERSED") ||
        typeof refund_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(refund_date) || typeof reason !== "string" ||
        !money(claim_amount) || !money(refund_amount) || typeof claim_currency !== "string" || typeof refund_currency !== "string" ||
        typeof agreed_rate !== "string" || !/^\d{1,12}\.\d{8}$/.test(agreed_rate) || typeof rate_direction !== "string" ||
        typeof can_reverse !== "boolean" || (can_reverse && status !== "POSTED") ||
        (journal_number !== undefined && typeof journal_number !== "string") ||
        (claim_journal_number !== undefined && typeof claim_journal_number !== "string")) invalidResponse();
    return { id, document_number, status, refund_date, reason, claim_amount, claim_currency, refund_amount, refund_currency,
      agreed_rate, rate_direction, can_reverse, journal_number, claim_journal_number, reversal: parseReversal(row.reversal, status) };
  });
  return { results, count: data.count, entry: parseRefundEntry(data.entry) };
}

export async function postPurchaseRefund(purchaseId: number, returnId: number, payload: PurchaseRefundInput, key: string, signal: AbortSignal) {
  const reply = responseRecord(await post(`${returnPath(purchaseId, returnId)}refunds/`, payload, signal, "POST", key));
  if (!positiveId(reply.id)) invalidResponse();
}

export async function reversePurchaseRefund(purchaseId: number, returnId: number, refundId: number, reason: string, key: string, signal: AbortSignal) {
  if (!positiveId(refundId)) invalidResponse();
  const path = `${returnPath(purchaseId, returnId)}refunds/${refundId}/reverse/`;
  const reply = responseRecord(await post(path, { reason }, signal, "POST", key));
  if (reply.id !== refundId) invalidResponse();
}
