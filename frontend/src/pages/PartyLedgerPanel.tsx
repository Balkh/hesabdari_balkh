import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Button } from "../components";
import { partyLedgerLabels } from "../i18n/partyLedger";
import { translations, type Language } from "../i18n/translations";
import { ApiRequestError } from "../services/api";
import {
  getPartyLedger, getPartyLedgerDimensions, ledgerPageSize,
  type LedgerDimension, type LedgerPage, type LedgerQuery,
} from "../services/partyLedgerApi";
import { actionsStyle, cellStyle, fieldStyle, gridStyle, stackStyle, tableStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";

type LoadError = "denied" | "unavailable";
const loadError = (error: unknown): LoadError =>
  error instanceof ApiRequestError && [401, 403].includes(error.status) ? "denied" : "unavailable";

export function PartyLedgerPanel({ partyId, language }: { partyId: number; language: Language }) {
  const [open, setOpen] = useState(false);
  return <details className="party-ledger-panel" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{partyLedgerLabels[language].title}</summary>
    {open && <PartyLedgerStatement partyId={partyId} language={language} />}
  </details>;
}

function PartyLedgerStatement({ partyId, language }: { partyId: number; language: Language }) {
  const d = partyLedgerLabels[language], t = translations[language];
  const [dimensions, setDimensions] = useState<LedgerDimension[] | LoadError | null>(null);
  const [fields, setFields] = useState<LedgerQuery | null>(null);
  const [query, setQuery] = useState<LedgerQuery | null>(null);
  const [statement, setStatement] = useState<LedgerPage | LoadError | null>(null);
  const [invalid, setInvalid] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    getPartyLedgerDimensions(partyId, controller.signal).then(values => {
      if (controller.signal.aborted) return;
      setDimensions(values);
      if (values.length) {
        const initial = { ...values[0], date_from: "", date_to: "", page: 1 };
        setFields(initial);
        setQuery(initial);
      }
    }).catch(error => {
      if (!controller.signal.aborted) setDimensions(loadError(error));
    });
    return () => controller.abort();
  }, [partyId]);

  useEffect(() => {
    if (!query) return;
    const controller = new AbortController();
    getPartyLedger(partyId, query, controller.signal).then(result => {
      if (!controller.signal.aborted) setStatement(result);
    }).catch(error => {
      if (!controller.signal.aborted) setStatement(loadError(error));
    });
    return () => controller.abort();
  }, [partyId, query]);

  function show(next: LedgerQuery) {
    setStatement(null);
    setQuery(next);
  }

  if (!dimensions) return <p role="status">{t.loading}</p>;
  if (typeof dimensions === "string") return <p role="alert">{t[dimensions]}</p>;
  if (!fields || !query) return <p>{d.noActivity}</p>;
  const currencies = [...new Set(dimensions.map(item => item.currency))];
  const types = dimensions.filter(item => item.currency === fields.currency);
  const results = typeof statement === "string" ? null : statement;
  const pages = Math.max(1, Math.min(100000, Math.ceil((results?.count ?? 0) / ledgerPageSize)));
  return <div className="party-ledger-body" style={stackStyle}>
    <form style={stackStyle} onSubmit={event => {
      event.preventDefault();
      const invalidRange = !!fields.date_from && !!fields.date_to && fields.date_from > fields.date_to;
      setInvalid(invalidRange);
      if (!invalidRange) show({ ...fields, page: 1 });
    }}>
      <div style={gridStyle}>
        <label>{t.currency}<select name="ledger_currency" style={fieldStyle} value={fields.currency} onChange={event => {
          const next = dimensions.find(item => item.currency === event.target.value);
          if (next) setFields({ ...fields, ...next });
        }}>{currencies.map(currency => <option key={currency}>{currency}</option>)}</select></label>
        <label>{d.type}<select name="ledger_balance_type" style={fieldStyle} value={fields.balance_type} onChange={event => {
          const next = types.find(item => item.balance_type === event.target.value);
          if (next) setFields({ ...fields, ...next });
        }}>{types.map(item => <option value={item.balance_type} key={item.balance_type}>{d[item.balance_type]}</option>)}</select></label>
        <label>{d.from}<input name="ledger_from" style={fieldStyle} type="date" dir="ltr" value={fields.date_from}
          onChange={event => setFields({ ...fields, date_from: event.target.value })} />
          {language === "fa" && fields.date_from && <small><bdi>{displayDraftDate(fields.date_from, language)}</bdi></small>}</label>
        <label>{d.to}<input name="ledger_to" style={fieldStyle} type="date" dir="ltr" value={fields.date_to}
          onChange={event => setFields({ ...fields, date_to: event.target.value })} />
          {language === "fa" && fields.date_to && <small><bdi>{displayDraftDate(fields.date_to, language)}</bdi></small>}</label>
      </div>
      {invalid && <p role="alert">{d.invalid}</p>}
      <div style={actionsStyle}><Button type="submit">{d.apply}</Button></div>
    </form>
    {statement === null && <p role="status">{t.loading}</p>}
    {typeof statement === "string" && <p role="alert">{t[statement]}</p>}
    {results && <>
      <dl className="party-ledger-balances">
        <div data-ledger-balance="opening"><dt>{d.opening}</dt><dd><bdi>{results.opening} {query.currency}</bdi></dd></div>
        <div data-ledger-balance="closing"><dt>{d.closing}</dt><dd><bdi>{results.closing} {query.currency}</bdi></dd></div>
      </dl>
      {results.rows.length ? <div className="draft-register party-ledger-register">
        <table role="table" style={tableStyle} aria-label={d.title}>
          <thead role="rowgroup"><tr role="row">
            {[d.day, d.debit, d.credit, d.running, ...(results.canViewJournals ? [d.journal, d.source] : [])]
              .map(label => <th role="columnheader" scope="col" style={cellStyle} key={label}>{label}</th>)}
          </tr></thead>
          <tbody role="rowgroup">{results.rows.map(row => <tr role="row" key={row.id}>
            <LedgerCell label={d.day} identity><time dateTime={row.posting_date}><bdi>{displayDraftDate(row.posting_date, language)}</bdi></time></LedgerCell>
            <LedgerCell label={d.debit}><bdi>{row.debit}</bdi></LedgerCell>
            <LedgerCell label={d.credit}><bdi>{row.credit}</bdi></LedgerCell>
            <LedgerCell label={d.running}><strong><bdi>{row.running_balance}</bdi></strong></LedgerCell>
            {row.journal && <>
              <LedgerCell label={d.journal}><bdi>{row.journal.number}</bdi></LedgerCell>
              <LedgerCell label={d.source}>
                <bdi>{row.journal.source_id || row.journal.reference || "—"}</bdi>
                {row.journal.document && <Link className="party-ledger-source-link"
                  to={`/${row.journal.document.domain}/posted/${row.journal.document.id}`}>
                  {row.journal.document.domain === "purchases" && row.journal.source_type !== "PURCHASE" ?
                    d.openRelatedPurchase : d.openSource}
                </Link>}
              </LedgerCell>
            </>}
          </tr>)}</tbody>
        </table>
      </div> : <p>{t.empty}</p>}
      {pages > 1 && <div style={actionsStyle}>
        <Button variant="secondary" disabled={query.page <= 1} onClick={() => show({ ...query, page: query.page - 1 })}>{t.previous}</Button>
        <span>{t.page} <bdi>{query.page} / {pages}</bdi></span>
        <Button variant="secondary" disabled={query.page >= pages} onClick={() => show({ ...query, page: query.page + 1 })}>{t.next}</Button>
      </div>}
    </>}
  </div>;
}

function LedgerCell({ label, identity, children }: { label: string; identity?: boolean; children: ReactNode }) {
  return <td role="cell" className="register-cell" data-kind={identity ? "identity" : undefined} style={cellStyle}>
    <span className="register-cell-label" aria-hidden="true">{label}</span>{children}
  </td>;
}
