import { useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import type { PurchaseRefundEntry, PurchaseRefundInput } from "../services/purchaseReturnsApi";
import { fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate, normalizeDraftDigits } from "./draftForm";

function scaledDecimal(value: string, scale: number): bigint {
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole + fraction.padEnd(scale, "0"));
}

export function PurchaseRefundForm({ entry, language, busy, onPost }: {
  entry: PurchaseRefundEntry; language: Language; busy: boolean; onPost: (input: PurchaseRefundInput) => void;
}) {
  const d = draftLabels[language];
  const [amount, setAmount] = useState("");
  const [currency, setCurrency] = useState(entry.currencies.includes(entry.claim_currency) ? entry.claim_currency : "");
  const [rate, setRate] = useState("");
  const [date, setDate] = useState("");
  const [reason, setReason] = useState("");
  const cross = !!currency && currency !== entry.claim_currency;
  const claimInBase = entry.claim_currency === entry.base_currency;
  const cap = scaledDecimal(entry.remaining_claim, 2);
  const cents = /^\d{1,18}(?:\.\d{1,2})?$/.test(amount) ? scaledDecimal(amount, 2) : 0n;
  const rateUnits = /^\d{1,12}(?:\.\d{1,4})?$/.test(rate) ? scaledDecimal(rate, 4) : 0n;
  let cashCents = cents;
  if (cross) {
    const numerator = claimInBase ? cents * 10_000n : cents * rateUnits;
    const divisor = claimInBase ? rateUnits : 10_000n;
    // Match the accounting service's half-up rounding to the nearest cent.
    cashCents = divisor > 0n ? (numerator * 2n + divisor) / (divisor * 2n) : 0n;
  }
  const cashValid = cashCents > 0n && cashCents < 10n ** 20n;
  const cash = `${cashCents / 100n}.${String(cashCents % 100n).padStart(2, "0")}`;
  const valid = cents > 0n && cents <= cap && entry.currencies.includes(currency) &&
    (!cross || (!!entry.base_currency && rateUnits > 0n)) && cashValid && date >= entry.return_date && !!reason.trim();

  return <div className="purchase-refund-entry">
    <p className="posting-help">{d.purchaseRefundRemaining} <strong><bdi>{entry.remaining_claim} {entry.claim_currency}</bdi></strong></p>
    {cap > 0n && entry.currencies.length > 0 && <details className="purchase-refund-create">
      <summary>{d.newPurchaseRefund}</summary>
      <form className="posting-form" onSubmit={event => {
        event.preventDefault();
        if (busy || !valid) return;
        onPost({ refund_date: date, refund_currency: currency, claim_amount: amount, ...(cross ? { rate } : {}),
          reason: reason.trim() });
      }}>
        <label>{d.purchaseRefundClaim} <bdi>({entry.claim_currency})</bdi>
          <input name="purchase_refund_amount" style={fieldStyle} dir="ltr" inputMode="decimal" maxLength={21}
            required disabled={busy} value={amount} onChange={event => setAmount(normalizeDraftDigits(event.target.value))} /></label>
        {cents > cap && <p className="posting-help">{d.purchaseRefundAmountLimit}</p>}
        <label>{d.purchaseRefundCurrency}<select name="purchase_refund_currency" style={fieldStyle} required disabled={busy}
          value={currency} onChange={event => { setCurrency(event.target.value); setRate(""); }}>
          <option value="">{d.purchaseRefundChooseCurrency}</option>
          {entry.currencies.map(code => <option key={code} value={code}>{code}</option>)}
        </select></label>
        {cross && <label>{d.exchangeRate} <bdi>{claimInBase ? currency : entry.claim_currency} → {entry.base_currency}</bdi>
          <input name="purchase_refund_rate" style={fieldStyle} dir="ltr" inputMode="decimal" maxLength={17}
            required disabled={busy} value={rate} onChange={event => setRate(normalizeDraftDigits(event.target.value))} /></label>}
        {cashValid && (!cross || rateUnits > 0n) && currency && <p className="posting-quantity" data-complete="true">
          {d.purchaseRefundCash} <strong><bdi>{cash} {currency}</bdi></strong></p>}
        <label>{d.purchaseRefundDateGregorian}<input name="purchase_refund_date" style={fieldStyle} type="date" dir="ltr"
          min={entry.return_date} value={date} required disabled={busy} onChange={event => setDate(event.target.value)} />
          {language === "fa" && date && <small><bdi>{displayDraftDate(date, language)}</bdi></small>}</label>
        <label>{d.purchaseRefundReason}<textarea name="purchase_refund_reason" style={fieldStyle} dir="auto" rows={3}
          maxLength={500} required disabled={busy} value={reason} onChange={event => setReason(event.target.value)} /></label>
        <p className="posting-help">{d.purchaseRefundPostingEffects}</p>
        <Button type="submit" disabled={busy || !valid}>{d.postPurchaseRefund}</Button>
      </form>
    </details>}
  </div>;
}
