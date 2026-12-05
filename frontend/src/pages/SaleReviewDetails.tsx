import { useId, useState } from "react";
import { Button } from "../components";
import { draftReferenceName } from "../components/DraftReferenceDialog";
import { draftLabels } from "../i18n/drafts";
import { translations, type Language } from "../i18n/translations";
import { saleEvidenceDownloadUrl, type DraftDocument, type PostingAllocation, type DocumentEvidenceKind, type SaleSubmission } from "../services/draftApi";
import { fieldStyle, stackStyle } from "../theme/sharedStyles";
import { displayDraftDate, type DraftValues } from "./draftForm";
import { DocumentEvidencePanel } from "./DocumentEvidencePanel";
import { CommercialApprovalPanel } from "./CommercialApprovalPanel";
import { SalePostingEditor, SalePostingReceipt } from "./SalePostingPanel";

export function SaleReviewDetails({ document, submission, values, language, onSource, onAssign, onReturn, onAttach,
  onApprove, onRevoke, onPost, busy }: {
  document: DraftDocument; submission: SaleSubmission; values: DraftValues; language: Language; onSource: () => void;
  onAssign?: (reviewer: string, reason: string) => void; onReturn?: (reason: string) => void;
  onAttach?: (kind: DocumentEvidenceKind, file: File) => void;
  onApprove?: (invoiceId: number) => void; onRevoke?: (reason: string) => void;
  onPost?: (allocations: PostingAllocation[]) => void; busy: boolean;
}) {
  const t = translations[language], d = draftLabels[language];
  const lineHeading = useId();
  const historyHeading = useId();
  const [returnReason, setReturnReason] = useState("");
  const { header, lines } = values;
  const submittedTime = new Intl.DateTimeFormat(language === "fa" ? "fa-AF" : "en", {
    timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).format(new Date(submission.submitted_at));
  const payment = header.payment_mode === "CREDIT" ? d.credit : header.payment_mode === "CASH" ? d.cash : "—";
  const channel = header.channel === "RETAIL" ? d.retail : header.channel === "WHOLESALE" ? d.wholesale : "—";
  const origin = submission.source_form;
  const assignment = submission.assign_review?.current ?? submission.assignment;

  function reference(kind: "customer" | "product" | "unit", id?: string) {
    const option = document.references[`${kind}:${id}`];
    return option ? draftReferenceName(option, language) : id ? `#${id}` : "—";
  }

  return <div className="sale-review">
    <dl className="review-totals">
      <div><dt>{d.subtotal}</dt><dd><bdi>{submission.subtotal}</bdi></dd></div>
      <div><dt>{d.totalDiscount}</dt><dd><bdi>{submission.total_discount}</bdi></dd></div>
      <div className="review-total"><dt>{d.total}</dt><dd><bdi dir="ltr">{submission.total} <small>{document.currency_code}</small></bdi></dd></div>
    </dl>
    <DocumentEvidencePanel key={`evidence:${submission.evidence.files[0]?.id ?? "empty"}`}
      evidence={submission.evidence} language={language}
      downloadUrl={fileId => saleEvidenceDownloadUrl(document.id, fileId, !!submission.assignment)}
      onAttach={onAttach} busy={busy} />
    <div className="review-layout">
      <div className="review-commercial">
        <dl className="review-facts">
          <div><dt>{t.customer}</dt><dd><bdi>{reference("customer", header.customer)}</bdi></dd></div>
          <div><dt>{d.channel}</dt><dd>{channel}</dd></div>
          <div><dt>{d.payment}</dt><dd>{payment}</dd></div>
          {header.rate && <div><dt>{d.exchangeRate}</dt><dd><bdi>{header.rate}</bdi></dd></div>}
          {header.rate_date && <div><dt>{d.rateDate}</dt><dd><bdi>{header.rate_date}</bdi></dd></div>}
        </dl>
        <section aria-labelledby={lineHeading} className="review-lines">
          <h4 id={lineHeading}>{d.saleLines}</h4>
          <ul>{lines.map(line => <li key={line.id ?? line.key}>
            <div className="review-item-name"><bdi>{reference("product", line.fields.product)}</bdi></div>
            <dl className="review-item-values">
              <div><dt>{d.quantity}</dt><dd><bdi>{line.fields.quantity}</bdi> <bdi>{reference("unit", line.fields.unit)}</bdi></dd></div>
              <div><dt>{d.unitPrice}</dt><dd><bdi>{line.fields.unit_price}</bdi></dd></div>
              <div><dt>{d.discount}</dt><dd><bdi>{line.fields.discount}</bdi></dd></div>
            </dl>
          </li>)}</ul>
        </section>
      </div>
      <section aria-labelledby={historyHeading} className="review-trace">
        <h4 id={historyHeading}>{d.submissionRecord}</h4>
        <dl>
          <div><dt>{d.submittedOn}</dt><dd><time dateTime={submission.submitted_at}>
            <bdi>{displayDraftDate(submission.submitted_at, language)}</bdi> <bdi>{submittedTime} UTC</bdi>
          </time></dd></div>
          <div><dt>{d.submittedBy}</dt><dd><bdi>{submission.submitted_by}</bdi></dd></div>
          <div><dt>{d.submittedVersion}</dt><dd><bdi dir="ltr" className="register-id">{submission.version.slice(0, 12)}…</bdi></dd></div>
          {origin && <div><dt>{d.sourceRevision}</dt><dd><bdi>{origin.revision}</bdi></dd></div>}
        </dl>
        <details><summary>{d.showVersion}</summary><code dir="ltr">{submission.version}</code></details>
        {origin && <Button type="button" variant="secondary" onClick={onSource}>{d.sourceForm} <bdi>#{origin.id}</bdi></Button>}
        {(assignment || (submission.assign_review && onAssign)) && <div className="review-assignment" style={stackStyle}>
          <h4>{d.reviewAssignment}</h4>
          {assignment && <dl>
            <div><dt>{d.reviewer}</dt><dd><bdi>{assignment.reviewer}</bdi></dd></div>
            <div><dt>{d.assignedOn}</dt><dd><bdi>{displayDraftDate(assignment.assigned_at, language)}</bdi></dd></div>
            <div><dt>{d.assignmentReason}</dt><dd dir="auto">{assignment.reason}</dd></div>
          </dl>}
          {submission.assign_review && onAssign && <form key={assignment?.id} style={stackStyle} onSubmit={event => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            const reviewer = String(form.get("reviewer") ?? "").trim();
            const reason = String(form.get("reason") ?? "").trim();
            if (reviewer && reason && !busy) onAssign(reviewer, reason);
          }}>
            <label>{d.reviewerUsername}<input style={fieldStyle} name="reviewer" dir="auto" maxLength={150} required disabled={busy} /></label>
            <label>{d.assignmentReason}<textarea style={fieldStyle} name="reason" dir="auto" maxLength={500} required disabled={busy} /></label>
            <Button type="submit" disabled={busy}>{assignment ? d.replaceReviewer : d.assignReviewer}</Button>
          </form>}
        </div>}
        {onReturn && <details className="review-return-action">
          <summary>{d.returnAction}</summary>
          <form onSubmit={event => {
            event.preventDefault();
            if (returnReason.trim() && !busy) onReturn(returnReason.trim());
          }}>
            <label>{d.returnReason}
              <textarea style={fieldStyle} name="return_reason" dir="auto" rows={3} maxLength={500} required
                value={returnReason} onChange={event => setReturnReason(event.target.value)} disabled={busy} />
            </label>
            <Button type="submit" disabled={busy || !returnReason.trim()}>{d.confirmReturn}</Button>
          </form>
        </details>}
      </section>
    </div>
    <CommercialApprovalPanel key={submission.approval ? `approved:${submission.approval.id}` :
      `choose-invoice:${submission.evidence.files[0]?.id ?? "empty"}`}
      saleId={document.id} submission={submission} language={language} busy={busy} onApprove={onApprove} onRevoke={onRevoke} />
    {onPost && <SalePostingEditor language={language} lines={lines} references={document.references} busy={busy} onPost={onPost} />}
    {submission.posting && <SalePostingReceipt language={language} lines={lines} references={document.references}
      posting={submission.posting} />}
  </div>;
}
