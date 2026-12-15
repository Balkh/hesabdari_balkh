import { useId } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import type { PurchaseSubmission } from "../services/draftApi";
import { displayDraftDate } from "./draftForm";

export function PurchasePostingPanel({ language, submission, warehouse, currency, inTransit, busy, onPost }: {
  language: Language; submission: PurchaseSubmission; warehouse?: string; currency: string; inTransit: boolean; busy: boolean;
  onPost: () => void;
}) {
  const d = draftLabels[language];
  const heading = useId();
  const { posting } = submission;
  if (posting) return <section className="purchase-posting posting-receipt" aria-labelledby={heading}>
    <h4 id={heading}>{d.purchasePosting}</h4>
    <dl className="commercial-approval-facts">
      <div><dt>{d.purchasePostedBy}</dt><dd><bdi>{posting.posted_by}</bdi></dd></div>
      <div><dt>{d.postedOn}</dt><dd><time dateTime={posting.posted_at}>
        <bdi>{displayDraftDate(posting.posted_at, language)}</bdi></time></dd></div>
      {posting.journal_number && <div><dt>{d.postingJournal}</dt><dd><bdi>{posting.journal_number}</bdi></dd></div>}
    </dl>
  </section>;
  if (!submission.can_post) return null;
  return <details className="purchase-posting">
    <summary>{d.purchasePosting}</summary>
    <form className="posting-form" onSubmit={event => {
      event.preventDefault();
      if (!busy) onPost();
    }}>
      <dl className="commercial-approval-facts">
        {warehouse && <div><dt>{d.warehouse}</dt><dd><bdi>{warehouse}</bdi></dd></div>}
        <div><dt>{d.total}</dt><dd><bdi>{submission.total} {currency}</bdi></dd></div>
      </dl>
      <p className="posting-help">{inTransit ? d.transitPurchasePostingEffects : d.purchasePostingEffects}</p>
      <Button type="submit" disabled={busy}>{d.confirmPurchasePosting}</Button>
    </form>
  </details>;
}
