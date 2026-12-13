import { useEffect, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import { translations, type Language } from "../i18n/translations";
import { getPurchaseRefunds, purchaseReturnPageSize, type PurchaseRefundInput, type PurchaseRefunds } from "../services/purchaseReturnsApi";
import { actionsStyle, fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";
import { PurchaseRefundForm } from "./PurchaseRefundForm";

export function PurchaseReversalAction({ language, busy, kind, onReverse }: {
  language: Language; busy: boolean; kind: "return" | "refund"; onReverse: (reason: string) => void;
}) {
  const d = draftLabels[language];
  const [reason, setReason] = useState("");
  const refund = kind === "refund";
  return <details className={`purchase-${kind}-reverse-action review-return-action`}>
    <summary>{refund ? d.reversePurchaseRefund : d.reversePurchaseReturn}</summary>
    <form className="commercial-approval-form" onSubmit={event => {
      event.preventDefault();
      if (!busy && reason.trim()) onReverse(reason.trim());
    }}>
      <p className="posting-help">{refund ? d.purchaseRefundReversalEffects : d.purchaseReturnReversalEffects}</p>
      <label>{d.purchaseReturnReversalReason}<textarea name={`purchase_${kind}_reversal_reason`} style={fieldStyle}
        dir="auto" rows={3} maxLength={500} required disabled={busy} value={reason} onChange={event => setReason(event.target.value)} /></label>
      <Button type="submit" variant="danger" disabled={busy || !reason.trim()}>
        {refund ? d.confirmPurchaseRefundReversal : d.confirmPurchaseReturnReversal}
      </Button>
    </form>
  </details>;
}

export function PurchaseRefundHistory({ purchaseId, returnId, language, busy, onPost, onReverse }: {
  purchaseId: number; returnId: number; language: Language; busy: boolean;
  onPost: (input: PurchaseRefundInput, onSaved: () => void) => void;
  onReverse: (refundId: number, reason: string, onSaved: () => void) => void;
}) {
  const d = draftLabels[language], t = translations[language];
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState(1);
  const [refresh, setRefresh] = useState(0);
  const [data, setData] = useState<PurchaseRefunds | "error" | null>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    getPurchaseRefunds(purchaseId, returnId, page, controller.signal).then(result => {
      if (!controller.signal.aborted) setData(result);
    }).catch(() => {
      if (!controller.signal.aborted) setData("error");
    });
    return () => controller.abort();
  }, [open, purchaseId, returnId, page, refresh]);

  function reload() {
    setData(null);
    setRefresh(current => current + 1);
  }

  function movePage(next: number) {
    setData(null);
    setPage(next);
  }

  return <details className="purchase-refund-history" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{d.purchaseRefundHistory}</summary>
    <div className="purchase-refund-history-content">
      {data === null && <p role="status">{t.loading}</p>}
      {data === "error" && <div style={actionsStyle}>
        <p role="alert">{t.unavailable}</p>
        <Button variant="secondary" onClick={reload}>{t.refresh}</Button>
      </div>}
      {data && data !== "error" && <>
        {data.entry && <PurchaseRefundForm entry={data.entry} language={language} busy={busy}
          onPost={input => onPost(input, () => { setPage(1); reload(); })} />}
        {data.results.length ? <ul className="warehouse-execution-list" role="list">
          {data.results.map(item => <li key={item.id}>
            <div className="warehouse-execution-identity">
              <strong><bdi>{item.document_number}</bdi></strong>
              <span className="document-state" data-tone={item.status === "POSTED" ? "done" : "returned"}>
                {item.status === "POSTED" ? d.financiallyPosted : d.purchaseRefundReversed}
              </span>
            </div>
            <dl className="warehouse-execution-quantities">
              <div><dt>{d.purchaseRefundClaim}</dt><dd><bdi>{item.claim_amount} {item.claim_currency}</bdi></dd></div>
              <div><dt>{d.purchaseRefundCash}</dt><dd><bdi>{item.refund_amount} {item.refund_currency}</bdi></dd></div>
              {item.claim_currency !== item.refund_currency && <div><dt>{d.exchangeRate}</dt>
                <dd><bdi>{item.agreed_rate} · {item.rate_direction.replace("->", " → ")}</bdi></dd></div>}
              <div><dt>{d.purchaseRefundDate}</dt><dd><time dateTime={item.refund_date}>
                <bdi>{displayDraftDate(item.refund_date, language)}</bdi></time></dd></div>
              {item.journal_number && <div><dt>{item.claim_journal_number ? d.purchaseRefundCashJournal : d.postingJournal}</dt>
                <dd><bdi>{item.journal_number}</bdi></dd></div>}
              {item.claim_journal_number && <div><dt>{d.purchaseRefundClaimJournal}</dt><dd><bdi>{item.claim_journal_number}</bdi></dd></div>}
            </dl>
            <p dir="auto">{item.reason}</p>
            {item.can_reverse && <PurchaseReversalAction kind="refund" language={language} busy={busy}
              onReverse={reason => onReverse(item.id, reason, reload)} />}
            {item.reversal && <aside className="purchase-refund-reversal-record purchase-return-reversal-record review-return-note"
              aria-label={d.purchaseReturnReversalRecord}>
              <h6>{d.purchaseReturnReversalRecord}</h6>
              <dl className="warehouse-execution-quantities">
                {item.reversal.reversed_by && <div><dt>{d.purchaseReturnReversedBy}</dt><dd><bdi>{item.reversal.reversed_by}</bdi></dd></div>}
                <div><dt>{d.purchaseReturnReversedOn}</dt><dd><time dateTime={item.reversal.reversed_at}>
                  <bdi>{displayDraftDate(item.reversal.reversed_at, language)}</bdi></time></dd></div>
                {item.reversal.journal_number && <div><dt>{item.reversal.claim_journal_number ? d.purchaseRefundCashJournal : d.postingJournal}</dt>
                  <dd><bdi>{item.reversal.journal_number}</bdi></dd></div>}
                {item.reversal.claim_journal_number && <div><dt>{d.purchaseRefundClaimJournal}</dt>
                  <dd><bdi>{item.reversal.claim_journal_number}</bdi></dd></div>}
              </dl>
              <p dir="auto">{item.reversal.reason}</p>
            </aside>}
          </li>)}
        </ul> : <p className="posting-help">{t.empty}</p>}
        {data.count > purchaseReturnPageSize && <div style={actionsStyle}>
          <Button variant="secondary" disabled={busy || page <= 1} onClick={() => movePage(page - 1)}>{t.previous}</Button>
          <bdi>{number.format(page)}</bdi>
          <Button variant="secondary" disabled={busy || page >= 100000 || page * purchaseReturnPageSize >= data.count}
            onClick={() => movePage(page + 1)}>{t.next}</Button>
        </div>}
      </>}
    </div>
  </details>;
}
