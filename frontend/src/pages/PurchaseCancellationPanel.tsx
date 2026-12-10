import { useId, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import type { PurchaseSubmission } from "../services/draftApi";
import { fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";

export function PurchaseCancellationPanel({ language, submission, busy, onCancel }: {
  language: Language; submission: PurchaseSubmission; busy: boolean; onCancel: (reason: string) => void;
}) {
  const d = draftLabels[language];
  const heading = useId();
  const [reason, setReason] = useState("");
  const { cancellation } = submission;
  if (cancellation) return <section className="review-return-note purchase-cancellation" aria-labelledby={heading}>
    <h4 id={heading}>{d.purchaseCancelled}</h4>
    <dl className="commercial-approval-facts">
      <div><dt>{d.cancelledBy}</dt><dd><bdi>{cancellation.cancelled_by}</bdi></dd></div>
      <div><dt>{d.cancelledOn}</dt><dd><time dateTime={cancellation.cancelled_at}>
        <bdi>{displayDraftDate(cancellation.cancelled_at, language)}</bdi>
      </time></dd></div>
    </dl>
    <p dir="auto">{cancellation.reason}</p>
  </section>;
  if (!submission.can_cancel) return null;
  return <details className="review-return-action purchase-cancellation">
    <summary>{d.cancelPurchase}</summary>
    <form className="commercial-approval-form" onSubmit={event => {
      event.preventDefault();
      if (!busy && reason.trim()) onCancel(reason.trim());
    }}>
      <p className="posting-help">{d.purchaseCancelPrompt}</p>
      <label>{d.cancellationReason}<textarea name="purchase_cancellation_reason" style={fieldStyle} dir="auto"
        rows={3} maxLength={500} required disabled={busy} value={reason} onChange={event => setReason(event.target.value)} /></label>
      <Button type="submit" variant="danger" disabled={busy || !reason.trim()}>{d.cancelPurchaseConfirm}</Button>
    </form>
  </details>;
}
