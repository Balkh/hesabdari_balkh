import { invalidResponse, positiveId, post, request, responseRecord } from "./api";
import type { ReferenceOption } from "./draftApi";

export const stockPageSize = 20;
export const movementTypes = [
  "OPENING", "PURCHASE_RECEIPT", "PURCHASE_RETURN", "SALES_ISSUE", "SALES_RETURN",
  "TRANSFER_IN", "TRANSFER_OUT", "ADJUSTMENT_IN", "ADJUSTMENT_OUT", "SHORTAGE",
] as const;
export type MovementType = typeof movementTypes[number];
export type StockQuery = { page: number; q: string; balance: "all" | "nonzero" };
export type MovementQuery = { page: number; date_from: string; date_to: string; movement_type: MovementType | "" };
export type StockItem = {
  product_id: number; code: string; name: string; name_fa: string; unit: string; unit_fa: string; on_hand: string;
  can_transfer: boolean;
};
export type WarehouseTransferInput = {
  product_id: number; destination_id: number; quantity: number; movement_date: string; reference: string; reason: string;
};
type Movement = { id: number; movement_date: string; movement_type: MovementType; quantity: number; can_view_transfer: boolean };
type TransferWarehouse = { id: number; name: string; name_fa: string };
export type WarehouseTransfer = {
  source: TransferWarehouse; destination: TransferWarehouse; movement_date: string;
  quantity: number; reference: string; reason: string;
};
export type StockPage<T = StockItem> = { count: number; rows: T[] };
export type MovementPage = StockPage<Movement>;

function stockPath(id: number) {
  if (!positiveId(id)) invalidResponse();
  return `/warehouses/${id}/stock/`;
}

async function fetchPage(path: string, warehouseId: number, page: number, params: URLSearchParams, signal: AbortSignal) {
  params.set("page", String(page));
  params.set("page_size", String(stockPageSize));
  const data = responseRecord(await request(`${path}?${params}`, { signal }));
  const { count, results } = data;
  if (data.warehouse_id !== warehouseId || data.page !== page || data.page_size !== stockPageSize ||
      typeof count !== "number" || !Number.isSafeInteger(count) || count < 0 ||
      !Array.isArray(results) || results.length > Math.min(count, stockPageSize)) invalidResponse();
  return { data, count, results };
}

export async function getWarehouseStock(warehouseId: number, query: StockQuery, signal: AbortSignal): Promise<StockPage> {
  const { count, results } = await fetchPage(stockPath(warehouseId), warehouseId, query.page,
    new URLSearchParams({ q: query.q, balance: query.balance }), signal);
  const rows = results.map((value): StockItem => {
    const { product_id, code, name, name_fa, unit, unit_fa, on_hand, can_transfer } = responseRecord(value);
    if (!positiveId(product_id) || typeof code !== "string" || typeof name !== "string" || typeof name_fa !== "string" ||
        typeof unit !== "string" || typeof unit_fa !== "string" || typeof on_hand !== "string" ||
        !/^-?\d{1,20}$/.test(on_hand) || typeof can_transfer !== "boolean") invalidResponse();
    return { product_id, code, name, name_fa, unit, unit_fa, on_hand, can_transfer };
  });
  return { count, rows };
}

export async function getWarehouseMovements(warehouseId: number, productId: number, query: MovementQuery,
  signal: AbortSignal): Promise<MovementPage> {
  if (!positiveId(productId)) invalidResponse();
  const params = new URLSearchParams();
  if (query.date_from) params.set("date_from", query.date_from);
  if (query.date_to) params.set("date_to", query.date_to);
  if (query.movement_type) params.set("movement_type", query.movement_type);
  const { data, count, results } = await fetchPage(`${stockPath(warehouseId)}${productId}/movements/`,
    warehouseId, query.page, params, signal);
  if (data.product_id !== productId) invalidResponse();
  const rows = results.map((value): Movement => {
    const { id, movement_date, movement_type, quantity, can_view_transfer } = responseRecord(value);
    const kind = movementTypes.find(type => type === movement_type);
    if (!positiveId(id) || typeof movement_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(movement_date) ||
        !kind || typeof quantity !== "number" || !Number.isSafeInteger(quantity) || !quantity) invalidResponse();
    return { id, movement_date, movement_type: kind, quantity, can_view_transfer: can_view_transfer === true };
  });
  return { count, rows };
}

function transferWarehouse(value: unknown): TransferWarehouse {
  const { id, name, name_fa } = responseRecord(value);
  if (!positiveId(id) || typeof name !== "string" || typeof name_fa !== "string") invalidResponse();
  return { id, name, name_fa };
}

export async function getWarehouseTransfer(warehouseId: number, productId: number, movementId: number,
  signal: AbortSignal): Promise<WarehouseTransfer> {
  if (!positiveId(productId) || !positiveId(movementId)) invalidResponse();
  const data = responseRecord(await request(`${stockPath(warehouseId)}${productId}/movements/${movementId}/transfer/`, { signal }));
  const { movement_date, quantity, reference, reason } = data;
  const source = transferWarehouse(data.source), destination = transferWarehouse(data.destination);
  if (data.product_id !== productId || data.movement_id !== movementId || source.id === destination.id ||
      (source.id !== warehouseId && destination.id !== warehouseId) || typeof movement_date !== "string" ||
      !/^\d{4}-\d{2}-\d{2}$/.test(movement_date) || !positiveId(quantity) ||
      typeof reference !== "string" || typeof reason !== "string") invalidResponse();
  return { source, destination, movement_date, quantity, reference, reason };
}

export async function getTransferDestinations(warehouseId: number, query: { page: number; page_size: number; q?: string },
  signal: AbortSignal): Promise<{ count: number; results: ReferenceOption[] }> {
  const params = new URLSearchParams({ page: String(query.page), page_size: String(query.page_size), q: query.q ?? "" });
  const { warehouse_id, page, page_size, count, results } = responseRecord(
    await request(`${stockPath(warehouseId)}transfers/?${params}`, { signal }),
  );
  if (warehouse_id !== warehouseId || page !== query.page || page_size !== query.page_size ||
      typeof count !== "number" || !Number.isSafeInteger(count) || count < 0 ||
      !Array.isArray(results) || results.length > Math.min(count, query.page_size)) invalidResponse();
  return { count, results: results.map(raw => {
    const { id, name, name_fa } = responseRecord(raw);
    if (!positiveId(id) || id === warehouseId || typeof name !== "string" || typeof name_fa !== "string") invalidResponse();
    return { value: String(id), name, name_fa };
  }) };
}

export async function postWarehouseTransfer(warehouseId: number, input: WarehouseTransferInput, key: string, signal: AbortSignal) {
  const result = responseRecord(await post(`${stockPath(warehouseId)}transfers/`, input, signal, "POST", key));
  if (!positiveId(result.id) || result.reference !== input.reference) invalidResponse();
  return input.reference;
}
