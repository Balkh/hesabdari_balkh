import { useEffect, useRef, useState } from "react";
import { Button } from "../components";
import { translations, type Language } from "../i18n/translations";
import { warehouseStockLabels } from "../i18n/warehouseStock";
import { warehouseTransitLabels } from "../i18n/warehouseTransit";
import { ApiRequestError } from "../services/api";
import {
  getWarehouseTransit, getWarehouseTransitReceipts, transitStatuses,
  type PostedTransitReceipt, type StockPage, type TransitLot, type TransitQuery, type TransitReceipt,
} from "../services/warehouseStockApi";
import { actionsStyle, cellStyle, fieldStyle, gridStyle, stackStyle, tableStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";
import { WarehousePager } from "./WarehouseStockPanel";
import { WarehouseTransitReceiptForm } from "./WarehouseTransitReceiptForm";

type ReadIssue = "denied" | "unavailable";
const readIssue = (error: unknown): ReadIssue => error instanceof ApiRequestError && [401, 403].includes(error.status)
  ? "denied" : "unavailable";
const initial = { page: 1, q: "", status: "OPEN" } as const;

type RegisterProps = { warehouseId: number; language: Language; onStockReceived: () => void };

export function WarehouseTransitPanel({ warehouseId, language, onStockReceived }: RegisterProps) {
  const [open, setOpen] = useState(false);
  return <details className="warehouse-transit-panel" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{warehouseTransitLabels[language].register}</summary>
    {open && <TransitRegister warehouseId={warehouseId} language={language} onStockReceived={onStockReceived} />}
  </details>;
}

function TransitRegister({ warehouseId, language, onStockReceived }: RegisterProps) {
  const d = warehouseTransitLabels[language], t = translations[language];
  const [query, setQuery] = useState<TransitQuery>(initial);
  const [result, setResult] = useState<StockPage<TransitLot> | ReadIssue | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [receiving, setReceiving] = useState<TransitLot | null>(null);
  const [postedReceipt, setPostedReceipt] = useState<PostedTransitReceipt | null>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");

  useEffect(() => {
    const controller = new AbortController();
    getWarehouseTransit(warehouseId, query, controller.signal).then(page => {
      if (!controller.signal.aborted) setResult(page);
    }).catch(error => {
      if (!controller.signal.aborted) setResult(readIssue(error));
    });
    return () => controller.abort();
  }, [query, warehouseId]);

  function load(next: TransitQuery) {
    setResult(null);
    setSelected(null);
    setQuery(next);
  }

  function receiptSaved(receipt: PostedTransitReceipt) {
    setPostedReceipt(receipt);
    setReceiving(null);
    load({ ...query, page: 1 });
    if (receipt.company_quantity > 0) onStockReceived();
  }

  return <div className="warehouse-stock-body" style={stackStyle}>
    <form style={stackStyle} onSubmit={event => {
      event.preventDefault();
      const fields = new FormData(event.currentTarget);
      const status = transitStatuses.find(item => item === fields.get("transit_status")) ?? "all";
      load({ page: 1, q: String(fields.get("transit_search") ?? "").trim(), status });
    }}>
      <div style={gridStyle}>
        <label>{warehouseStockLabels[language].search}<input name="transit_search" style={fieldStyle} dir="auto" maxLength={200} /></label>
        <label>{t.status}<select name="transit_status" style={fieldStyle} defaultValue={initial.status}>
          <option value="all">{t.all}</option>
          {transitStatuses.map(status => <option key={status} value={status}>{d[status]}</option>)}
        </select></label>
      </div>
      <div style={actionsStyle}>
        <Button type="submit">{t.search}</Button>
        <Button type="button" variant="secondary" onClick={() => load({ ...query })}>{t.refresh}</Button>
      </div>
    </form>
    {postedReceipt && <p role="status" className="warehouse-transit-receipt-status">
      {d.received} {d.company} <bdi>{number.format(postedReceipt.company_quantity)}</bdi> · {d.custody}{" "}
      <bdi>{number.format(postedReceipt.customer_custody_quantity)}</bdi>
    </p>}
    {result === null ? <p role="status">{t.loading}</p> : typeof result === "string" ? <p role="alert">{t[result]}</p> : <>
      {result.rows.length ? <ul className="warehouse-execution-list warehouse-transit-list" role="list">
        {result.rows.map(lot => {
          const name = language === "fa" ? lot.name_fa || lot.name : lot.name;
          const unit = language === "fa" ? lot.unit_fa || lot.unit : lot.unit;
          return <li key={lot.id} style={stackStyle}>
            <div className="warehouse-transit-heading">
              <div><strong><bdi>{name}</bdi></strong><small><bdi>{lot.code}</bdi> · {d.lot} <bdi>{number.format(lot.id)}</bdi></small></div>
              <span>{d[lot.status]}</span>
            </div>
            <p className="warehouse-transit-date">{d.ownershipDate} <time dateTime={lot.ownership_date}>
              <bdi>{displayDraftDate(lot.ownership_date, language)}</bdi>
            </time></p>
            <dl className="warehouse-transit-quantities">
              <div><dt>{d.original}</dt><dd><bdi>{number.format(lot.original_quantity)}</bdi> <bdi>{unit}</bdi></dd></div>
              <div><dt>{d.remaining}</dt><dd><bdi>{number.format(lot.remaining_quantity)}</bdi> <bdi>{unit}</bdi></dd></div>
              <div><dt>{d.receivedHere}</dt><dd><bdi>{number.format(lot.received_here)}</bdi> <bdi>{unit}</bdi></dd></div>
            </dl>
            {(lot.received_here > 0 || lot.can_receive) && <div style={actionsStyle}>
              {lot.received_here > 0 && <Button type="button" variant="secondary" aria-expanded={selected === lot.id}
                onClick={() => setSelected(selected === lot.id ? null : lot.id)}>{d.receipts}</Button>}
              {lot.can_receive && <Button type="button" variant="secondary" aria-haspopup="dialog"
                onClick={() => { setPostedReceipt(null); setReceiving(lot); }}>{d.receive}</Button>}
            </div>}
            {selected === lot.id && <TransitReceipts warehouseId={warehouseId} lotId={lot.id} language={language} />}
          </li>;
        })}
      </ul> : <p>{t.empty}</p>}
      <WarehousePager page={query.page} count={result.count} language={language} move={page => load({ ...query, page })} />
    </>}
    {receiving && <WarehouseTransitReceiptForm warehouseId={warehouseId} lot={receiving} language={language}
      onClose={() => setReceiving(null)} onSaved={receiptSaved} />}
  </div>;
}

function TransitReceipts({ warehouseId, lotId, language }: { warehouseId: number; lotId: number; language: Language }) {
  const d = warehouseTransitLabels[language], t = translations[language];
  const heading = useRef<HTMLHeadingElement>(null);
  const [page, setPage] = useState(1);
  const [result, setResult] = useState<StockPage<TransitReceipt> | ReadIssue | null>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");
  const quantityLabels = [d.quantity, d.company, d.custody];

  useEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    getWarehouseTransitReceipts(warehouseId, lotId, page, controller.signal).then(data => {
      if (!controller.signal.aborted) setResult(data);
    }).catch(error => {
      if (!controller.signal.aborted) setResult(readIssue(error));
    });
    return () => controller.abort();
  }, [warehouseId, lotId, page]);

  return <section className="warehouse-movement-history warehouse-transit-receipts" aria-label={d.receipts} style={stackStyle}>
    <h5 ref={heading} tabIndex={-1}>{d.receipts}</h5>
    {result === null ? <p role="status">{t.loading}</p> : typeof result === "string" ? <p role="alert">{t[result]}</p> : <>
      {result.rows.length ? <div className="draft-register warehouse-transit-receipt-table"><table role="table" style={tableStyle} aria-label={d.receipts}>
        <thead role="rowgroup"><tr role="row">
          {[d.receiptDate, ...quantityLabels].map(label => <th key={label} role="columnheader" scope="col" style={cellStyle}>{label}</th>)}
        </tr></thead>
        <tbody role="rowgroup">{result.rows.map(receipt => <tr key={receipt.id} role="row">
          <td role="cell" style={cellStyle}>
            <span className="register-cell-label" aria-hidden="true">{d.receiptDate}</span>
            <time dateTime={receipt.receipt_date}><bdi>{displayDraftDate(receipt.receipt_date, language)}</bdi></time>
          </td>
          {[receipt.quantity, receipt.company_quantity, receipt.customer_custody_quantity].map((quantity, index) =>
            <td key={quantityLabels[index]} role="cell" style={cellStyle}>
              <span className="register-cell-label" aria-hidden="true">{quantityLabels[index]}</span>
              <bdi>{number.format(quantity)}</bdi>
            </td>)}
        </tr>)}</tbody>
      </table></div> : <p>{t.empty}</p>}
      <WarehousePager page={page} count={result.count} language={language} move={next => { setResult(null); setPage(next); }} />
    </>}
  </section>;
}
