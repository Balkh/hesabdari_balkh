import { invalidResponse, positiveId, post, request, responseRecord } from "./api";

type ProductLabel = { product_code: string; product_name: string; product_name_fa: string };
type ReturnSource = ProductLabel & {
  id: number; reference: string; received_quantity: number; remaining_quantity: number; warehouse_quantity: number;
};
type Reversal = { reason: string; reversed_at: string; reversed_by: string | null; journal_number?: string };
type ReturnRecord = ProductLabel & {
  id: number; document_number: string; status: "POSTED" | "REVERSED"; return_date: string;
  quantity: number; amount: string; reason: string; source_reference: string; journal_number?: string;
  can_reverse: boolean; refund_blocks_reversal: boolean; reversal?: Reversal;
};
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
    const { can_reverse, refund_blocks_reversal } = row;
    if (!positiveId(id) || typeof document_number !== "string" || (status !== "POSTED" && status !== "REVERSED") ||
        typeof return_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(return_date) || !positiveId(quantity) ||
        typeof amount !== "string" || !/^\d{1,18}\.\d{2}$/.test(amount) || typeof reason !== "string" ||
        typeof source_reference !== "string" || (journal_number !== undefined && typeof journal_number !== "string") ||
        typeof can_reverse !== "boolean" || typeof refund_blocks_reversal !== "boolean" ||
        (can_reverse && refund_blocks_reversal) || (status !== "POSTED" && (can_reverse || refund_blocks_reversal))) invalidResponse();
    let reversal: Reversal | undefined;
    if (row.reversal !== undefined) {
      const detail = responseRecord(row.reversal);
      if (status !== "REVERSED" || typeof detail.reason !== "string" || typeof detail.reversed_at !== "string" ||
          !Number.isFinite(Date.parse(detail.reversed_at)) ||
          !(detail.reversed_by === null || typeof detail.reversed_by === "string") ||
          (detail.journal_number !== undefined && typeof detail.journal_number !== "string")) invalidResponse();
      reversal = { reason: detail.reason, reversed_at: detail.reversed_at, reversed_by: detail.reversed_by,
        journal_number: detail.journal_number };
    }
    return { ...productLabel(row), id, document_number, status, return_date, quantity, amount, reason, source_reference, journal_number,
      can_reverse, refund_blocks_reversal, reversal };
  });
  return { canCreate: data.can_create, sources, results, count: history.count };
}

export async function postPurchaseReturn(id: number, payload: PurchaseReturnInput, key: string, signal: AbortSignal) {
  const reply = responseRecord(await post(returnsPath(id), payload, signal, "POST", key));
  if (!positiveId(reply.id)) invalidResponse();
}

export async function reversePurchaseReturn(purchaseId: number, returnId: number, reason: string, key: string, signal: AbortSignal) {
  if (!positiveId(returnId)) invalidResponse();
  const reply = responseRecord(await post(returnsPath(purchaseId) + returnId + "/reverse/", { reason }, signal, "POST", key));
  if (reply.id !== returnId) invalidResponse();
}
