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

function csrfToken(): string {
  const cookie = document.cookie.split(";").map(part => part.trim()).find(part => part.startsWith("csrftoken="));
  if (!cookie) throw new ApiRequestError(0, "csrf_unavailable");
  try {
    const value = decodeURIComponent(cookie.slice("csrftoken=".length));
    if (!/^[A-Za-z0-9]{32}$/.test(value)) throw new Error("invalid CSRF cookie");
    return value;
  } catch {
    throw new ApiRequestError(0, "csrf_unavailable");
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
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

async function post<T>(path: string, input: object, signal?: AbortSignal, method: "POST" | "PATCH" = "POST"): Promise<T> {
  await request("/security/csrf/", { signal });
  signal?.throwIfAborted();
  return request<T>(path, {
    method, signal,
    headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
    body: JSON.stringify(input),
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
export type PartyDetail = PartySummary & { phone?: string; address?: string; note?: string };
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
  const fields = [r.phone, r.address, r.note];
  if (fields.every(v => v === undefined)) return summary;
  if (typeof r.phone !== "string" || typeof r.address !== "string" || typeof r.note !== "string")
    invalidPartyResponse();
  return { ...summary, phone: r.phone, address: r.address, note: r.note };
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
export type CatalogResource = "categories" | "uom";
export type CatalogIdentity = { id: number; name: string; name_fa: string; is_active: boolean };
export type CatalogInput = Pick<CatalogIdentity, "name" | "name_fa">;
export type CatalogQuery = Pick<PartyQuery, "q" | "active" | "page" | "page_size">;
export type CatalogPageResult = { count: number; page: number; page_size: number; results: CatalogIdentity[] };
function catalogPath(resource: CatalogResource, id?: number): string {
  if (resource !== "categories" && resource !== "uom") throw new ApiRequestError(0, "invalid_catalog_resource");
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
  return { count: r.count, page: r.page, page_size: r.page_size, results };
}
export async function getCatalogIdentity(resource: CatalogResource, id: number, signal?: AbortSignal): Promise<CatalogIdentity> {
  const row = checkedIdentity(await request(catalogPath(resource, id), { signal }));
  if (row.id !== id) invalidPartyResponse();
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
