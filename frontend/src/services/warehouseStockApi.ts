import { invalidResponse, positiveId, request, responseRecord } from "./api";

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
};
type Movement = { id: number; movement_date: string; movement_type: MovementType; quantity: number };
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
    const { product_id, code, name, name_fa, unit, unit_fa, on_hand } = responseRecord(value);
    if (!positiveId(product_id) || typeof code !== "string" || typeof name !== "string" || typeof name_fa !== "string" ||
        typeof unit !== "string" || typeof unit_fa !== "string" || typeof on_hand !== "string" ||
        !/^-?\d{1,20}$/.test(on_hand)) invalidResponse();
    return { product_id, code, name, name_fa, unit, unit_fa, on_hand };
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
    const { id, movement_date, movement_type, quantity } = responseRecord(value);
    const kind = movementTypes.find(type => type === movement_type);
    if (!positiveId(id) || typeof movement_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(movement_date) ||
        !kind || typeof quantity !== "number" || !Number.isSafeInteger(quantity) || !quantity) invalidResponse();
    return { id, movement_date, movement_type: kind, quantity };
  });
  return { count, rows };
}
