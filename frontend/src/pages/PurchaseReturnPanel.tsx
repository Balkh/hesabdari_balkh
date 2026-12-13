import { useEffect, useId, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import { translations, type Language } from "../i18n/translations";
import { type PurchaseReturnInput, type PurchaseReturns, getPurchaseReturns, purchaseReturnPageSize } from "../services/purchaseReturnsApi";
import { actionsStyle, fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate, normalizeDraftDigits } from "./draftForm";

function PurchaseReturnReverseAction({ language, busy, onReverse }: {
  language: Language; busy: boolean; onReverse: (reason: string) => void;
}) {
  const d = draftLabels[language];
  const [reason, setReason] = useState("");
  return <details className="purchase-return-reverse-action review-return-action">
    <summary>{d.reversePurchaseReturn}</summary>
    <form className="commercial-approval-form" onSubmit={event => {
      event.preventDefault();
      if (!busy && reason.trim()) onReverse(reason.trim());
    }}>
      <p className="posting-help">{d.purchaseReturnReversalEffects}</p>
      <label>{d.purchaseReturnReversalReason}<textarea name="purchase_return_reversal_reason" style={fieldStyle}
        dir="auto" rows={3} maxLength={500} required disabled={busy} value={reason} onChange={event => setReason(event.target.value)} /></label>
      <Button type="submit" variant="danger" disabled={busy || !reason.trim()}>{d.confirmPurchaseReturnReversal}</Button>
    </form>
  </details>;
}

export function PurchaseReturnPanel({ purchaseId, purchaseDate, currency, language, busy, onPost, onReverse }: {
  purchaseId: number; purchaseDate: string; currency: string; language: Language; busy: boolean;
  onPost: (payload: PurchaseReturnInput, onSaved: () => void) => void;
  onReverse: (returnId: number, reason: string, onSaved: () => void) => void;
}) {
  const d = draftLabels[language], t = translations[language];
  const heading = useId();
  const [page, setPage] = useState(1);
  const [refresh, setRefresh] = useState(0);
  const [data, setData] = useState<PurchaseReturns | "error" | null>(null);
  const [sourceId, setSourceId] = useState("");
  const [quantity, setQuantity] = useState("");
  const [date, setDate] = useState("");
  const [reason, setReason] = useState("");
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");
  const record = data === "error" ? null : data;
  const source = record?.sources.find(item => String(item.id) === sourceId);
  const maximum = source ? Math.min(source.remaining_quantity, source.warehouse_quantity) : 0;
  const units = /^[0-9]{1,10}$/.test(quantity) ? Number(quantity) : 0;
  const productName = (item: { product_name: string; product_name_fa: string }) =>
    language === "fa" ? item.product_name_fa || item.product_name : item.product_name;

  useEffect(() => {
    const controller = new AbortController();
    getPurchaseReturns(purchaseId, page, controller.signal).then(result => {
      if (!controller.signal.aborted) setData(result);
    }).catch(() => {
      if (!controller.signal.aborted) setData("error");
    });
    return () => controller.abort();
  }, [purchaseId, page, refresh]);

  function reload() {
    setData(null);
    setRefresh(current => current + 1);
  }

  function movePage(next: number) {
    setData(null);
    setPage(next);
  }

  return <section className="warehouse-execution purchase-returns" aria-labelledby={heading}>
    <div style={actionsStyle}>
      <h4 id={heading}>{d.purchaseReturns}</h4>
      <Button variant="secondary" onClick={reload} disabled={busy || data === null}>{t.refresh}</Button>
    </div>
    {data === null && <p role="status">{t.loading}</p>}
    {data === "error" && <p role="alert">{t.unavailable}</p>}
    {record?.canCreate && <details className="purchase-return-action">
      <summary>{d.newPurchaseReturn}</summary>
      {record.sources.some(item => item.remaining_quantity > 0 && item.warehouse_quantity > 0) ?
        <form className="posting-form" onSubmit={event => {
          event.preventDefault();
          if (busy || !source || units < 1 || units > maximum || !date || date < purchaseDate || !reason.trim()) return;
          onPost({ source_movement_id: source.id, quantity: units, return_date: date, reason: reason.trim() }, () => {
            setQuantity("");
            setReason("");
            setPage(1);
            reload();
          });
        }}>
          <label>{d.purchaseReturnSource}<select name="return_source" style={fieldStyle} required disabled={busy} value={sourceId}
            onChange={event => { setSourceId(event.target.value); setQuantity(""); }}>
            <option value="">{d.choosePurchaseReturnSource}</option>
            {record.sources.map(item => <option key={item.id} value={item.id}
              disabled={!item.remaining_quantity || !item.warehouse_quantity}>
              {productName(item)} · {item.product_code} · {item.reference}
            </option>)}
          </select></label>
          {source && <dl className="warehouse-execution-quantities">
            <div><dt>{d.purchaseReturnRemaining}</dt><dd><bdi>{number.format(source.remaining_quantity)}</bdi></dd></div>
            <div><dt>{d.purchaseReturnStock}</dt><dd><bdi>{number.format(source.warehouse_quantity)}</bdi></dd></div>
          </dl>}
          <label>{d.quantity}<input name="return_quantity" style={fieldStyle} inputMode="numeric" dir="ltr"
            maxLength={10} required disabled={busy || !source} value={quantity}
            onChange={event => setQuantity(normalizeDraftDigits(event.target.value))} /></label>
          {units > maximum && <p className="posting-help">{d.purchaseReturnQuantityLimit}</p>}
          <label>{d.purchaseReturnDate}<input name="purchase_return_date" style={fieldStyle} type="date" required
            dir="ltr" min={purchaseDate} disabled={busy} value={date} onChange={event => setDate(event.target.value)} />
            {language === "fa" && date && <small><bdi>{displayDraftDate(date, language)}</bdi></small>}
          </label>
          <label>{d.purchaseReturnReason}<textarea name="purchase_return_reason" style={fieldStyle} dir="auto" rows={3}
            required maxLength={500} disabled={busy} value={reason} onChange={event => setReason(event.target.value)} /></label>
          <p className="posting-help">{d.purchaseReturnEffects}</p>
          <Button type="submit" disabled={busy || !source || units < 1 || units > maximum || !date ||
            date < purchaseDate || !reason.trim()}>{d.postPurchaseReturn}</Button>
        </form> : <p className="posting-help">{d.noPurchaseReturnStock}</p>}
    </details>}
    {record && <div className="purchase-return-history">
      <h5>{d.purchaseReturnHistory}</h5>
      {record.results.length ? <ul className="warehouse-execution-list" role="list">
        {record.results.map(item => <li key={item.id}>
          <div className="warehouse-execution-identity">
            <strong><bdi>{item.document_number}</bdi></strong>
            <bdi>{productName(item)} · {item.product_code}</bdi>
            <span className="document-state" data-tone={item.status === "POSTED" ? "done" : "returned"}>
              {item.status === "POSTED" ? d.financiallyPosted : d.purchaseReturnReversed}
            </span>
          </div>
          <dl className="warehouse-execution-quantities">
            <div><dt>{d.quantity}</dt><dd><bdi>{number.format(item.quantity)}</bdi></dd></div>
            <div><dt>{t.amount}</dt><dd><bdi>{item.amount} {currency}</bdi></dd></div>
            <div><dt>{d.returnDate}</dt><dd><time dateTime={item.return_date}><bdi>{displayDraftDate(item.return_date, language)}</bdi></time></dd></div>
            <div><dt>{d.purchaseReturnSource}</dt><dd><bdi>{item.source_reference}</bdi></dd></div>
            {item.journal_number && <div><dt>{d.postingJournal}</dt><dd><bdi>{item.journal_number}</bdi></dd></div>}
          </dl>
          <p dir="auto">{item.reason}</p>
          {item.refund_blocks_reversal && <p className="posting-help">{d.purchaseReturnRefundBlocked}</p>}
          {item.can_reverse && <PurchaseReturnReverseAction language={language} busy={busy}
            onReverse={reason => onReverse(item.id, reason, reload)} />}
          {item.reversal && <aside className="purchase-return-reversal-record review-return-note"
            aria-label={d.purchaseReturnReversalRecord}>
            <h6>{d.purchaseReturnReversalRecord}</h6>
            <dl className="warehouse-execution-quantities">
              {item.reversal.reversed_by && <div><dt>{d.purchaseReturnReversedBy}</dt><dd><bdi>{item.reversal.reversed_by}</bdi></dd></div>}
              <div><dt>{d.purchaseReturnReversedOn}</dt><dd><time dateTime={item.reversal.reversed_at}>
                <bdi>{displayDraftDate(item.reversal.reversed_at, language)}</bdi></time></dd></div>
              {item.reversal.journal_number && <div><dt>{d.postingJournal}</dt><dd><bdi>{item.reversal.journal_number}</bdi></dd></div>}
            </dl>
            <p dir="auto">{item.reversal.reason}</p>
          </aside>}
        </li>)}
      </ul> : <p className="posting-help">{t.empty}</p>}
      {record.count > purchaseReturnPageSize && <div style={actionsStyle}>
        <Button variant="secondary" disabled={busy || page <= 1} onClick={() => movePage(page - 1)}>{t.previous}</Button>
        <bdi>{number.format(page)}</bdi>
        <Button variant="secondary" disabled={busy || page >= 100000 || page * purchaseReturnPageSize >= record.count}
          onClick={() => movePage(page + 1)}>{t.next}</Button>
      </div>}
    </div>}
  </section>;
}
