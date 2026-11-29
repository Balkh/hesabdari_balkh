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

async function post<T>(path: string, input: object): Promise<T> {
  await request("/security/csrf/");
  return request<T>(path, {
    method: "POST",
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
