import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { ApiRequestError, getFiscalPeriods, getLandedCosts } from "../services/api";
import type { FiscalPeriod, LandedCost } from "../services/api";
import { translations, type Language } from "../i18n/translations";
import { Button, Card } from "../components";
import { tokens } from "../theme/tokens";

type LoadState<T> = { state: "loading" } | { state: "error"; denied: boolean } | { state: "ready"; rows: T[] };
function useRows<T>(load: (signal: AbortSignal) => Promise<T[]>) {
  const [result, setResult] = useState<LoadState<T>>({ state: "loading" });
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal).then(rows => {
      if (!controller.signal.aborted) setResult({ state: "ready", rows });
    }).catch(error => {
      if (!controller.signal.aborted) setResult({ state: "error", denied: error instanceof ApiRequestError && [401, 403].includes(error.status) });
    });
    return () => controller.abort();
  }, [load, version]);
  return { result, refresh: () => { setResult({ state: "loading" }); setVersion(v => v + 1); } };
}
function DataTable<T extends { id: number }>({ title, columns, load, render, language }: {
  title: string; columns: string[]; load: (signal: AbortSignal) => Promise<T[]>; render: (row: T) => ReactNode[]; language: Language;
}) {
  const t = translations[language];
  const { result, refresh } = useRows(load);
  const cell = { padding: tokens.spacing.sm, textAlign: "start" as const, borderBottom: "1px solid " + tokens.colors.border };
  return <Card><h2>{title}</h2><Button variant="secondary" onClick={refresh} disabled={result.state === "loading"}>{t.retry}</Button>
    {result.state === "loading" ? <p role="status">{t.loading}</p> :
      result.state === "error" ? <p role="alert">{result.denied ? t.denied : t.unavailable}</p> :
      result.rows.length === 0 ? <p>{t.empty}</p> :
      <div style={{ overflowX: "auto" }}><table style={{ width: "100%", borderCollapse: "collapse" }}>
        <thead><tr>{columns.map((column, i) => <th scope="col" key={i} style={cell}>{column}</th>)}</tr></thead>
        <tbody>{result.rows.map(row => <tr key={row.id}>{render(row).map((value, i) => <td key={i} style={cell}>{value}</td>)}</tr>)}</tbody>
      </table></div>}
  </Card>;
}
function stateLabel(status: string, language: Language) {
  const t = translations[language];
  return ({ OPEN: t.open, CLOSED: t.closed, LOCKED: t.locked, DRAFT: t.draft, POSTED: t.posted } as Record<string, string>)[status] ?? status;
}
const ltr = (value: string) => <bdi dir="ltr">{value}</bdi>;
export function FiscalPeriodsPage({ language }: { language: Language }) {
  const t = translations[language];
  return <DataTable<FiscalPeriod> language={language} title={t.periods} load={getFiscalPeriods}
    columns={[t.name, t.start, t.end, t.status]}
    render={row => [row.name, ltr(language === "fa" ? row.start_date_jalali : row.start_date),
      ltr(language === "fa" ? row.end_date_jalali : row.end_date), stateLabel(row.status, language)]}/>;
}
export function LandedCostsPage({ language }: { language: Language }) {
  const t = translations[language];
  return <DataTable<LandedCost> language={language} title={t.landed} load={getLandedCosts}
    columns={[t.number, t.payee, t.dateGregorian, t.currency, t.amount, t.afn, t.status]}
    render={row => [ltr(row.document_number), row.payee_name, ltr(row.cost_date), ltr(row.currency_code),
      ltr(row.amount), ltr(row.afn_amount), row.is_reversed ? t.reversed : stateLabel(row.status, language)]}/>;
}
