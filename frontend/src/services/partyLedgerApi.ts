import { invalidResponse, positiveId, request, responseRecord } from "./api";

const balanceTypes = ["RECEIVABLE", "PAYABLE", "CUSTOMER_CREDIT", "SUPPLIER_ADVANCE"] as const;
export type BalanceType = typeof balanceTypes[number];
export type LedgerDimension = { currency: string; balance_type: BalanceType };
export type LedgerQuery = LedgerDimension & { date_from: string; date_to: string; page: number };
export const ledgerPageSize = 20;

type SourceDocument = { domain: "purchases" | "sales"; id: number };
type JournalReference = { number: string; source_type: string; source_id: string; reference: string; document?: SourceDocument };
type LedgerRow = {
  id: number; posting_date: string; debit: string; credit: string; running_balance: string; journal?: JournalReference;
};
export type LedgerPage = {
  opening: string; closing: string; count: number; canViewJournals: boolean; rows: LedgerRow[];
};

function path(id: number) {
  if (!positiveId(id)) invalidResponse();
  return `/parties/${id}/ledger/`;
}

function dimension(value: unknown): LedgerDimension {
  const { currency, balance_type } = responseRecord(value);
  if (typeof currency !== "string" || !currency || currency.length > 3 ||
      !balanceTypes.some(type => type === balance_type)) invalidResponse();
  return { currency, balance_type: balance_type as BalanceType };
}

function money(value: unknown): value is string {
  return typeof value === "string" && /^-?\d+\.\d{2}$/.test(value);
}

export async function getPartyLedgerDimensions(id: number, signal: AbortSignal): Promise<LedgerDimension[]> {
  const data = responseRecord(await request(path(id), { signal }));
  if (!Array.isArray(data.dimensions)) invalidResponse();
  return data.dimensions.map(dimension);
}

export async function getPartyLedger(id: number, query: LedgerQuery, signal: AbortSignal): Promise<LedgerPage> {
  const params = new URLSearchParams({
    currency: query.currency, balance_type: query.balance_type, page: String(query.page), page_size: String(ledgerPageSize),
  });
  if (query.date_from) params.set("date_from", query.date_from);
  if (query.date_to) params.set("date_to", query.date_to);
  const data = responseRecord(await request(`${path(id)}?${params}`, { signal }));
  const { currency, balance_type } = dimension(data);
  const { opening_balance, closing_balance, count, can_view_journals } = data;
  if (currency !== query.currency || balance_type !== query.balance_type || data.page !== query.page ||
      data.page_size !== ledgerPageSize || typeof count !== "number" || !Number.isSafeInteger(count) || count < 0 ||
      !money(opening_balance) || !money(closing_balance) || typeof can_view_journals !== "boolean" ||
      !Array.isArray(data.results) || data.results.length > Math.min(count, ledgerPageSize)) invalidResponse();
  const rows = data.results.map((raw): LedgerRow => {
    const row = responseRecord(raw);
    const { id, posting_date, debit, credit, running_balance } = row;
    if (!positiveId(id) || typeof posting_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(posting_date) ||
        !money(debit) || !money(credit) || !money(running_balance)) invalidResponse();
    let journal: JournalReference | undefined;
    if (can_view_journals) {
      const { number, source_type, source_id, reference, document } = responseRecord(row.journal);
      if (typeof number !== "string" || typeof source_type !== "string" || typeof source_id !== "string" ||
          typeof reference !== "string") invalidResponse();
      journal = { number, source_type, source_id, reference };
      if (document !== undefined) {
        const { domain, id } = responseRecord(document);
        if ((domain !== "purchases" && domain !== "sales") || !positiveId(id)) invalidResponse();
        journal.document = { domain, id };
      }
    } else if (row.journal !== undefined) invalidResponse();
    return { id, posting_date, debit, credit, running_balance, journal };
  });
  return { opening: opening_balance, closing: closing_balance, count, canViewJournals: can_view_journals, rows };
}
