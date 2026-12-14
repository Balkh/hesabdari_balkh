export type ApiError = { error: { code: string; message: string; details?: unknown } };
export type CurrentUser = { id: number; username: string };
export type LoginInput = { username: string; password: string; totp_code?: string; recovery_code?: string };
export type FiscalPeriod = { id: number; name: string; start_date: string; end_date: string; start_date_jalali: string; end_date_jalali: string; status: string };
export type LandedCost = { id: number; document_number: string; payee_name: string; cost_date: string; currency_code: string; amount: string; afn_amount: string; status: string; is_reversed: boolean };

export class ApiRequestError extends Error {
  readonly status: number;
  readonly code: string;
  constructor(status: number, code: string) {
    super(code);
    this.status = status;
    this.code = code;
  }
}

function csrfToken(): string | undefined {
  const cookie = document.cookie.split(";").map(part => part.trim()).find(part => part.startsWith("csrftoken="));
  if (!cookie) return undefined;
  try {
    const value = decodeURIComponent(cookie.slice("csrftoken=".length));
    return /^[A-Za-z0-9]{32}$/.test(value) ? value : undefined;
  } catch {
    return undefined;
  }
}

export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch("/api/v1" + path, {
      ...init, credentials: "same-origin", cache: "no-store", redirect: "error",
      headers: { Accept: "application/json", ...init.headers },
    });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new ApiRequestError(0, "network_unavailable");
  }
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const body = data as ApiError | { error?: string } | null;
    const code = typeof body?.error === "string" ? body.error : body?.error?.code;
    throw new ApiRequestError(response.status, typeof code === "string" ? code : "request_failed");
  }
  if (data === null) throw new ApiRequestError(response.status, "invalid_response");
  return data as T;
}

export async function post<T>(path: string, input: object, signal?: AbortSignal,
  method: "POST" | "PATCH" | "PUT" = "POST", idempotencyKey?: string): Promise<T> {
  signal?.throwIfAborted();
  // Read the browser's current cookie on each request so login rotations take effect.
  let token = csrfToken();
  if (!token) {
    await request("/security/csrf/", { signal });
    token = csrfToken();
  }
  signal?.throwIfAborted();
  if (!token) throw new ApiRequestError(0, "csrf_unavailable");
  const multipart = input instanceof FormData;
  return request<T>(path, {
    method, signal,
    headers: {
      ...(multipart ? {} : { "Content-Type": "application/json" }), "X-CSRFToken": token,
      ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}),
    },
    body: multipart ? input : JSON.stringify(input),
  });
}

function checkedUser(data: unknown): CurrentUser {
  const user = data as CurrentUser | null;
  if (!user || !Number.isSafeInteger(user.id) || user.id <= 0 || typeof user.username !== "string" || !user.username) {
    throw new ApiRequestError(200, "invalid_response");
  }
  return { id: user.id, username: user.username };
}
export async function getCurrentUser(signal?: AbortSignal): Promise<CurrentUser> {
  return checkedUser(await request("/security/me/", { signal }));
}
export async function login(input: LoginInput): Promise<CurrentUser> {
  if (input.totp_code && input.recovery_code) throw new ApiRequestError(0, "choose_one_mfa");
  const admitted = checkedUser(await post("/security/auth/login/", input));
  const verified = await getCurrentUser();
  if (verified.id !== admitted.id || verified.username !== admitted.username) {
    throw new ApiRequestError(200, "session_mismatch");
  }
  return verified;
}
export async function logout(): Promise<void> {
  const result = await post<{ status: string }>("/security/auth/logout/", {});
  if (result.status !== "logged_out") throw new ApiRequestError(200, "invalid_response");
}
export async function getHealth(): Promise<{ status: string; database: string }> {
  return request("/health/");
}
function checkedList<T>(data: unknown, validate: (row: T) => boolean): T[] {
  if (!Array.isArray(data) || !data.every(row => row !== null && typeof row === "object" && validate(row))) {
    throw new ApiRequestError(200, "invalid_response");
  }
  return data;
}
export async function getFiscalPeriods(signal?: AbortSignal): Promise<FiscalPeriod[]> {
  return checkedList<FiscalPeriod>(await request("/fiscal-periods/", { signal }), row =>
    Number.isSafeInteger(row.id) && [row.name, row.start_date, row.end_date, row.start_date_jalali, row.end_date_jalali, row.status].every(v => typeof v === "string"));
}
export async function getLandedCosts(signal?: AbortSignal): Promise<LandedCost[]> {
  return checkedList<LandedCost>(await request("/purchases/landed-costs/", { signal }), row =>
    Number.isSafeInteger(row.id) && typeof row.is_reversed === "boolean" &&
    [row.document_number, row.payee_name, row.cost_date, row.currency_code, row.amount, row.afn_amount, row.status].every(v => typeof v === "string"));
}

export type PartySummary = {
  id: number; name: string; name_fa: string;
  is_customer: boolean; is_supplier: boolean; is_active: boolean;
};
export type PartyDetail = PartySummary & { phone?: string; address?: string; note?: string; can_view_ledger?: true };
export type PartyInput = {
  name: string; name_fa: string; is_customer: boolean; is_supplier: boolean;
  phone: string; address: string; note: string;
};
export type PartyQuery = {
  q?: string; role?: "customer" | "supplier" | "both"; active?: "true" | "false";
  page: number; page_size: number;
};
export type PartyPageResult = { count: number; page: number; page_size: number; results: PartySummary[] };

function invalidPartyResponse(): never { throw new ApiRequestError(200, "invalid_response"); }
function partyRecord(data: unknown): Record<string, unknown> {
  if (!data || typeof data !== "object" || Array.isArray(data)) invalidPartyResponse();
  return data as Record<string, unknown>;
}
function positiveId(id: unknown): id is number {
  return typeof id === "number" && Number.isSafeInteger(id) && id > 0;
}
export { partyRecord as responseRecord, invalidPartyResponse as invalidResponse, positiveId };
function checkedPartySummary(data: unknown): PartySummary {
  const r = partyRecord(data);
  if (!positiveId(r.id) || typeof r.name !== "string" || !r.name.trim() || typeof r.name_fa !== "string" ||
      typeof r.is_customer !== "boolean" || typeof r.is_supplier !== "boolean" ||
      typeof r.is_active !== "boolean" || !(r.is_customer || r.is_supplier)) invalidPartyResponse();
  return { id: r.id, name: r.name, name_fa: r.name_fa, is_customer: r.is_customer,
    is_supplier: r.is_supplier, is_active: r.is_active };
}
function checkedPartyDetail(data: unknown): PartyDetail {
  const r = partyRecord(data);
  const summary = checkedPartySummary(r);
  if (r.can_view_ledger !== undefined && r.can_view_ledger !== true) invalidPartyResponse();
  const detail: PartyDetail = r.can_view_ledger ? { ...summary, can_view_ledger: true } : summary;
  const fields = [r.phone, r.address, r.note];
  if (fields.every(v => v === undefined)) return detail;
  if (typeof r.phone !== "string" || typeof r.address !== "string" || typeof r.note !== "string")
    invalidPartyResponse();
  return { ...detail, phone: r.phone, address: r.address, note: r.note };
}
export async function getParties(query: PartyQuery, signal?: AbortSignal): Promise<PartyPageResult> {
  const params = new URLSearchParams({ page: String(query.page), page_size: String(query.page_size) });
  if (query.q) params.set("q", query.q);
  if (query.role) params.set("role", query.role);
  if (query.active) params.set("active", query.active);
  const r = partyRecord(await request("/parties/?" + params.toString(), { signal }));
  if (typeof r.count !== "number" || !Number.isSafeInteger(r.count) || r.count < 0 ||
      !positiveId(r.page) || !positiveId(r.page_size) || r.page !== query.page || r.page_size !== query.page_size ||
      r.page_size > 100 || !Array.isArray(r.results) || r.results.length > r.page_size ||
      r.results.length > r.count) invalidPartyResponse();
  const results = r.results.map(checkedPartySummary);
  if (new Set(results.map(row => row.id)).size !== results.length) invalidPartyResponse();
  return { count: r.count, page: r.page, page_size: r.page_size, results };
}
function partyPath(id: number): string {
  if (!positiveId(id)) throw new ApiRequestError(0, "invalid_party_id");
  return "/parties/" + id + "/";
}
export async function getParty(id: number, signal?: AbortSignal): Promise<PartyDetail> {
  const result = checkedPartyDetail(await request(partyPath(id), { signal }));
  if (result.id !== id) invalidPartyResponse();
  return result;
}
function checkedPartyMutation(data: unknown, expectedId?: number): number {
  const r = partyRecord(data);
  if (!positiveId(r.id) || (expectedId !== undefined && r.id !== expectedId)) invalidPartyResponse();
  return r.id;
}
export async function createParty(input: PartyInput, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post("/parties/", input, signal));
}
export async function updateParty(id: number, input: Partial<PartyInput>, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(partyPath(id), input, signal, "PATCH"), id);
}
export async function setPartyActive(id: number, is_active: boolean, reason: string, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(partyPath(id) + "active/", { is_active, reason }, signal), id);
}


// The identity master workspace shares one transport; URLs are closed over
// this explicit allowlist, never constructed from arbitrary user input.
export type CatalogResource = "categories" | "uom" | "warehouses";
export type CatalogIdentity = { id: number; name: string; name_fa: string; is_active: boolean };
export type CatalogInput = Pick<CatalogIdentity, "name" | "name_fa">;
export type CatalogQuery = Pick<PartyQuery, "q" | "active" | "page" | "page_size">;
export type CatalogDetails = CatalogIdentity & { can_edit?: boolean; can_set_active?: boolean;
  can_issue_sale_checks?: boolean; can_confirm_sale_handovers?: boolean; can_view_stock?: boolean };
export type CatalogPageResult = {
  count: number; page: number; page_size: number; results: CatalogIdentity[]; can_create: boolean;
};
function catalogPath(resource: CatalogResource, id?: number): string {
  if (resource !== "categories" && resource !== "uom" && resource !== "warehouses") throw new ApiRequestError(0, "invalid_catalog_resource");
  if (id !== undefined && !positiveId(id)) throw new ApiRequestError(0, "invalid_catalog_id");
  return "/" + resource + "/" + (id === undefined ? "" : id + "/");
}
function checkedIdentity(data: unknown): CatalogIdentity {
  const r = partyRecord(data);
  if (!positiveId(r.id) || typeof r.name !== "string" || !r.name.trim() ||
      typeof r.name_fa !== "string" || typeof r.is_active !== "boolean") invalidPartyResponse();
  return { id: r.id, name: r.name, name_fa: r.name_fa, is_active: r.is_active };
}
export async function getCatalog(resource: CatalogResource, query: CatalogQuery, signal?: AbortSignal): Promise<CatalogPageResult> {
  const params = new URLSearchParams({ page: String(query.page), page_size: String(query.page_size) });
  if (query.q) params.set("q", query.q);
  if (query.active) params.set("active", query.active);
  const r = partyRecord(await request(catalogPath(resource) + "?" + params.toString(), { signal }));
  if (typeof r.count !== "number" || !Number.isSafeInteger(r.count) || r.count < 0 ||
      !positiveId(r.page) || !positiveId(r.page_size) || r.page !== query.page || r.page_size !== query.page_size ||
      r.page_size > 100 || !Array.isArray(r.results) || r.results.length > r.page_size ||
      r.results.length > r.count) invalidPartyResponse();
  const results = r.results.map(checkedIdentity);
  if (new Set(results.map(row => row.id)).size !== results.length) invalidPartyResponse();
  if (r.can_create !== undefined && typeof r.can_create !== "boolean") invalidPartyResponse();
  return { count: r.count, page: r.page, page_size: r.page_size, results, can_create: r.can_create === true };
}
export async function getCatalogIdentity(resource: CatalogResource, id: number, signal?: AbortSignal): Promise<CatalogDetails> {
  const data = partyRecord(await request(catalogPath(resource, id), { signal }));
  const row: CatalogDetails = checkedIdentity(data);
  if (row.id !== id) invalidPartyResponse();
  for (const key of ["can_edit", "can_set_active", "can_issue_sale_checks", "can_confirm_sale_handovers", "can_view_stock"] as const) {
    if (data[key] === undefined) continue;
    if (typeof data[key] !== "boolean") invalidPartyResponse();
    row[key] = data[key];
  }
  return row;
}
export async function createCatalogIdentity(resource: CatalogResource, input: CatalogInput, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(catalogPath(resource), input, signal));
}
export async function updateCatalogIdentity(resource: CatalogResource, id: number, input: Partial<CatalogInput>, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(catalogPath(resource, id), input, signal, "PATCH"), id);
}
export async function setCatalogIdentityActive(resource: CatalogResource, id: number, is_active: boolean, reason: string, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(catalogPath(resource, id) + "active/", { is_active, reason }, signal), id);
}

export type ProductMinimum = { id: number; code: string; name: string; name_fa: string; primary_uom_id: number; secondary_uom_id: number | null };
export type ProductReferenceLabel = Pick<CatalogIdentity, "name" | "name_fa">;
export type ProductSummary = ProductMinimum & {
  category_id?: number;
  is_active?: boolean;
  category_label?: ProductReferenceLabel | null;
  primary_uom_label?: ProductReferenceLabel | null;
  secondary_uom_label?: ProductReferenceLabel | null;
  can_set_active?: boolean;
};
export type ProductDetails = ProductSummary & { category_id: number; is_active: boolean; barcode: string; brand: string; description: string;
  conversion_factor: string; ref_purchase_price: string | null; ref_sales_price: string | null;
  min_stock: string; max_stock: string | null; reorder_point: string | null };
export type ProductInput = { code: string; name: string; name_fa: string; category: number; primary_uom: number; secondary_uom: number | null;
  barcode: string; brand: string; description: string; conversion_factor: string; ref_purchase_price: string | null;
  ref_sales_price: string | null; min_stock: string; max_stock: string | null; reorder_point: string | null };
export type ProductPageResult = {
  count: number; page: number; page_size: number; results: ProductSummary[];
  can_filter_active: boolean; can_create: boolean;
};
const decimalString = (v: unknown): v is string => typeof v === "string" && /^-?[0-9]+(?:\.[0-9]+)?$/.test(v) && v.length <= 32;
const nullableDecimal = (v: unknown): v is string | null => v === null || decimalString(v);
function checkedProductReferenceLabel(data: unknown): ProductReferenceLabel | null {
  if (data === null) return null;
  const r = partyRecord(data);
  if (typeof r.name !== "string" || typeof r.name_fa !== "string") invalidPartyResponse();
  return { name: r.name, name_fa: r.name_fa };
}
function checkedProductSummary(data: unknown): ProductSummary {
  const r = partyRecord(data);
  if (!positiveId(r.id) || typeof r.code !== "string" || !r.code.trim() || typeof r.name !== "string" ||
      !r.name.trim() || typeof r.name_fa !== "string" || !positiveId(r.primary_uom_id) ||
      !(r.secondary_uom_id === null || positiveId(r.secondary_uom_id))) invalidPartyResponse();
  const minimum = { id: r.id, code: r.code, name: r.name, name_fa: r.name_fa, primary_uom_id: r.primary_uom_id, secondary_uom_id: r.secondary_uom_id };
  if (r.category_id === undefined && r.is_active === undefined) return minimum;
  if (!positiveId(r.category_id) || typeof r.is_active !== "boolean") invalidPartyResponse();
  const summary: ProductSummary = { ...minimum, category_id: r.category_id, is_active: r.is_active };
  for (const key of ["category_label", "primary_uom_label", "secondary_uom_label"] as const) {
    if (r[key] !== undefined) summary[key] = checkedProductReferenceLabel(r[key]);
  }
  if (r.can_set_active !== undefined) {
    if (typeof r.can_set_active !== "boolean") invalidPartyResponse();
    summary.can_set_active = r.can_set_active;
  }
  return summary;
}
export function editableProduct(row: ProductSummary | ProductDetails): row is ProductDetails {
  return "conversion_factor" in row;
}
function checkedProductDetail(data: unknown): ProductSummary | ProductDetails {
  const r = partyRecord(data);
  const summary = checkedProductSummary(r);
  const fields = ["barcode", "brand", "description", "conversion_factor", "ref_purchase_price", "ref_sales_price", "min_stock", "max_stock", "reorder_point"];
  // A minimum projection must never retain a private field even if present.
  if (summary.category_id === undefined || fields.every(key => r[key] === undefined)) return summary;
  if (typeof summary.is_active !== "boolean") invalidPartyResponse();
  if (typeof r.barcode !== "string" || typeof r.brand !== "string" || typeof r.description !== "string" ||
      !decimalString(r.conversion_factor) || !decimalString(r.min_stock) ||
      !nullableDecimal(r.ref_purchase_price) || !nullableDecimal(r.ref_sales_price) ||
      !nullableDecimal(r.max_stock) || !nullableDecimal(r.reorder_point)) invalidPartyResponse();
  return { ...summary, category_id: summary.category_id, is_active: summary.is_active, barcode: r.barcode, brand: r.brand, description: r.description, conversion_factor: r.conversion_factor,
    min_stock: r.min_stock, ref_purchase_price: r.ref_purchase_price, ref_sales_price: r.ref_sales_price,
    max_stock: r.max_stock, reorder_point: r.reorder_point };
}
function productPath(id?: number) {
  if (id !== undefined && !positiveId(id)) throw new ApiRequestError(0, "invalid_product_id");
  return "/products/" + (id === undefined ? "" : id + "/");
}
export async function getProducts(query: CatalogQuery, signal?: AbortSignal): Promise<ProductPageResult> {
  const params = new URLSearchParams({ page: String(query.page), page_size: String(query.page_size) });
  if (query.q) params.set("q", query.q);
  if (query.active) params.set("active", query.active);
  const r = partyRecord(await request(productPath() + "?" + params.toString(), { signal }));
  if (typeof r.count !== "number" || !Number.isSafeInteger(r.count) || r.count < 0 ||
      r.page !== query.page || r.page_size !== query.page_size || !positiveId(r.page) || !positiveId(r.page_size) ||
      r.page_size > 100 || !Array.isArray(r.results) || r.results.length > r.page_size || r.results.length > r.count) invalidPartyResponse();
  const results = r.results.map(checkedProductSummary);
  if (new Set(results.map(row => row.id)).size !== results.length) invalidPartyResponse();
  if ((r.can_filter_active !== undefined && typeof r.can_filter_active !== "boolean") ||
      (r.can_create !== undefined && typeof r.can_create !== "boolean")) invalidPartyResponse();
  return {
    count: r.count, page: r.page, page_size: r.page_size, results,
    can_filter_active: r.can_filter_active === true, can_create: r.can_create === true,
  };
}
export async function getProduct(id: number, signal?: AbortSignal): Promise<ProductSummary | ProductDetails> {
  const row = checkedProductDetail(await request(productPath(id), { signal }));
  if (row.id !== id) invalidPartyResponse();
  return row;
}
export async function createProduct(input: ProductInput, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(productPath(), input, signal));
}
export async function updateProduct(id: number, input: Partial<ProductInput>, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(productPath(id), input, signal, "PATCH"), id);
}
export async function setProductActive(id: number, is_active: boolean, reason: string, signal?: AbortSignal): Promise<number> {
  return checkedPartyMutation(await post(productPath(id) + "active/", { is_active, reason }, signal), id);
}
