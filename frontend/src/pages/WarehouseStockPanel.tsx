import { Fragment, useEffect, useRef, useState } from "react";
import { Button } from "../components";
import { translations, type Language } from "../i18n/translations";
import { warehouseStockLabels } from "../i18n/warehouseStock";
import { ApiRequestError } from "../services/api";
import {
  getWarehouseMovements, getWarehouseStock, movementTypes, stockPageSize,
  type MovementPage, type MovementQuery, type StockItem, type StockPage, type StockQuery,
} from "../services/warehouseStockApi";
import { actionsStyle, cellStyle, fieldStyle, gridStyle, stackStyle, tableStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";
import { WarehouseTransferDetails } from "./WarehouseTransferDetails";
import { WarehouseTransferForm } from "./WarehouseTransferForm";

type ReadError = "denied" | "unavailable";
const readError = (error: unknown): ReadError => error instanceof ApiRequestError && [401, 403].includes(error.status)
  ? "denied" : "unavailable";
const initialStock: StockQuery = { page: 1, q: "", balance: "all" };
const initialMovements: MovementQuery = { page: 1, date_from: "", date_to: "", movement_type: "" };

export function WarehouseStockPanel({ warehouseId, language, refreshVersion }: {
  warehouseId: number; language: Language; refreshVersion: number;
}) {
  const [open, setOpen] = useState(false);
  return <details className="warehouse-stock-panel" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{warehouseStockLabels[language].stock}</summary>
    {open && <StockList warehouseId={warehouseId} language={language} refreshVersion={refreshVersion} />}
  </details>;
}

function StockList({ warehouseId, language, refreshVersion }: { warehouseId: number; language: Language; refreshVersion: number }) {
  const d = warehouseStockLabels[language], t = translations[language];
  const [query, setQuery] = useState(initialStock);
  const [result, setResult] = useState<StockPage | ReadError | null>(null);
  const [selected, setSelected] = useState<StockItem | null>(null);
  const [transfer, setTransfer] = useState<StockItem | null>(null);
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState<string | null>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");

  useEffect(() => {
    const controller = new AbortController();
    getWarehouseStock(warehouseId, query, controller.signal).then(data => {
      if (!controller.signal.aborted) setResult(data);
    }).catch(error => {
      if (!controller.signal.aborted) setResult(readError(error));
    });
    return () => controller.abort();
  }, [warehouseId, query, refreshVersion]);

  function load(next: StockQuery) {
    setResult(null);
    setSelected(null);
    setTransfer(null);
    setQuery(next);
  }

  return <div className="warehouse-stock-body" style={stackStyle}>
    <form style={stackStyle} onSubmit={event => {
      event.preventDefault();
      if (busy) return;
      const fields = new FormData(event.currentTarget);
      load({ page: 1, q: String(fields.get("stock_search") ?? "").trim(),
        balance: fields.get("stock_balance") === "nonzero" ? "nonzero" : "all" });
    }}>
      <div style={gridStyle}>
        <label>{d.search}<input name="stock_search" dir="auto" style={fieldStyle} maxLength={200} /></label>
        <label>{d.onHand}<select name="stock_balance" style={fieldStyle}>
          <option value="all">{d.allStock}</option><option value="nonzero">{d.nonzero}</option>
        </select></label>
      </div>
      <div style={actionsStyle}>
        <Button type="submit" disabled={busy}>{t.search}</Button>
        <Button type="button" variant="secondary" disabled={busy} onClick={() => load({ ...query })}>{t.refresh}</Button>
      </div>
    </form>
    {receipt && <p role="status">{d.transferSaved} <bdi>{receipt}</bdi></p>}
    {result === null && <p role="status">{t.loading}</p>}
    {typeof result === "string" && <p role="alert">{t[result]}</p>}
    {result && typeof result !== "string" && <>
      {result.rows.length ? <ul className="warehouse-execution-list warehouse-stock-items" role="list">
        {result.rows.map(row => {
          const name = language === "fa" ? row.name_fa || row.name : row.name;
          const unit = language === "fa" ? row.unit_fa || row.unit : row.unit;
          return <li key={row.product_id}>
            <div className="warehouse-stock-row">
              <div><strong><bdi>{name}</bdi></strong><small><bdi>{row.code}</bdi></small></div>
              <div data-stock-on-hand={row.on_hand}><strong><bdi>{number.format(BigInt(row.on_hand))}</bdi></strong>
                <small><bdi>{unit}</bdi></small></div>
              <div className="warehouse-stock-actions" style={actionsStyle}>
                <Button variant="secondary" aria-label={d.movements + " " + name} disabled={busy}
                  aria-expanded={selected?.product_id === row.product_id} onClick={() => {
                    setTransfer(null);
                    setSelected(selected?.product_id === row.product_id ? null : row);
                  }}>{d.movements}</Button>
                {row.can_transfer && <Button variant="secondary" disabled={busy} aria-label={d.transfer + " " + name}
                  aria-expanded={transfer?.product_id === row.product_id} onClick={() => {
                    setSelected(null);
                    setReceipt(null);
                    setTransfer(transfer?.product_id === row.product_id ? null : row);
                  }}>{d.transfer}</Button>}
              </div>
            </div>
            {selected?.product_id === row.product_id && <MovementHistory warehouseId={warehouseId} productId={row.product_id}
              language={language} refreshVersion={refreshVersion} />}
            {transfer?.product_id === row.product_id && <WarehouseTransferForm warehouseId={warehouseId} item={row}
              language={language} busy={busy} onBusy={setBusy} onCancel={() => load({ ...query })}
              onSaved={reference => { setReceipt(reference); load({ ...query }); }} />}
          </li>;
        })}
      </ul> : <p>{t.empty}</p>}
      <WarehousePager page={query.page} count={result.count} language={language} busy={busy} move={page => load({ ...query, page })} />
    </>}
  </div>;
}

function MovementHistory({ warehouseId, productId, language, refreshVersion }: {
  warehouseId: number; productId: number; language: Language; refreshVersion: number;
}) {
  const d = warehouseStockLabels[language], t = translations[language];
  const [query, setQuery] = useState(initialMovements);
  const [result, setResult] = useState<MovementPage | ReadError | null>(null);
  const [dateError, setDateError] = useState(false);
  const [transferId, setTransferId] = useState<number | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en", { signDisplay: "always" });

  useEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    getWarehouseMovements(warehouseId, productId, query, controller.signal).then(data => {
      if (!controller.signal.aborted) setResult(data);
    }).catch(error => {
      if (!controller.signal.aborted) setResult(readError(error));
    });
    return () => controller.abort();
  }, [warehouseId, productId, query, refreshVersion]);

  function load(next: MovementQuery) {
    setResult(null);
    setQuery(next);
  }

  return <section className="warehouse-movement-history" aria-label={d.movements} style={stackStyle}>
    <h5 ref={heading} tabIndex={-1}>{d.movements}</h5>
    <form style={stackStyle} onSubmit={event => {
      event.preventDefault();
      const fields = new FormData(event.currentTarget);
      const from = String(fields.get("movement_from") ?? ""), to = String(fields.get("movement_to") ?? "");
      const inverted = !!from && !!to && from > to;
      setDateError(inverted);
      if (!inverted) load({ page: 1, date_from: from, date_to: to,
        movement_type: movementTypes.find(type => type === fields.get("movement_type")) ?? "" });
    }}>
      <div style={gridStyle}>
        <label>{d.from}<input name="movement_from" type="date" dir="ltr" style={fieldStyle} /></label>
        <label>{d.to}<input name="movement_to" type="date" dir="ltr" style={fieldStyle} /></label>
        <label>{d.type}<select name="movement_type" style={fieldStyle}>
          <option value="">{t.all}</option>
          {movementTypes.map(type => <option value={type} key={type}>{d[type]}</option>)}
        </select></label>
      </div>
      {dateError && <p role="alert">{d.invalidDates}</p>}
      <div style={actionsStyle}><Button type="submit">{t.search}</Button></div>
    </form>
    {result === null && <p role="status">{t.loading}</p>}
    {typeof result === "string" && <p role="alert">{t[result]}</p>}
    {result && typeof result !== "string" && <>
      {result.rows.length ? <div className="warehouse-movement-register">
        <table style={tableStyle} aria-label={d.movements}>
          <thead><tr>{[d.day, d.type, d.change].map(label => <th scope="col" style={cellStyle} key={label}>{label}</th>)}</tr></thead>
          <tbody>{result.rows.map(row => <Fragment key={row.id}>
            <tr className={row.can_view_transfer ? "warehouse-movement-with-action" : undefined}>
              <td style={cellStyle}><time dateTime={row.movement_date}><bdi>{displayDraftDate(row.movement_date, language)}</bdi></time></td>
              <td style={cellStyle}>{d[row.movement_type]}</td>
              <td style={cellStyle}><strong data-movement-quantity={row.quantity}><bdi>{number.format(row.quantity)}</bdi></strong></td>
            </tr>
            {row.can_view_transfer && <tr className="warehouse-movement-actions"><td colSpan={3} style={cellStyle}>
              <Button variant="secondary" aria-haspopup="dialog" onClick={() => setTransferId(row.id)}>
                {d.transferDetails}
              </Button>
            </td></tr>}
          </Fragment>)}</tbody>
        </table>
      </div> : <p>{t.empty}</p>}
      <WarehousePager page={query.page} count={result.count} language={language} move={page => load({ ...query, page })} />
    </>}
    {transferId !== null && <WarehouseTransferDetails warehouseId={warehouseId} productId={productId}
      movementId={transferId} language={language} onClose={() => setTransferId(null)} />}
  </section>;
}

export function WarehousePager({ page, count, language, move, busy = false }: {
  page: number; count: number; language: Language; move: (page: number) => void; busy?: boolean;
}) {
  const t = translations[language];
  const pages = Math.min(100000, Math.max(1, Math.ceil(count / stockPageSize)));
  if (pages <= 1) return null;
  return <div style={actionsStyle}>
    <Button variant="secondary" disabled={busy || page <= 1} onClick={() => move(page - 1)}>{t.previous}</Button>
    <span>{t.page} <bdi>{page} / {pages}</bdi></span>
    <Button variant="secondary" disabled={busy || page >= pages} onClick={() => move(page + 1)}>{t.next}</Button>
  </div>;
}
