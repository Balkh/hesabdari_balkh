import { useId, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import type { DocumentEvidenceFile, DraftDomain, SaleSubmission } from "../services/draftApi";
import { fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";

export function CommercialApprovalPanel({ domain, downloadUrl, submission, language, onApprove, onRevoke, busy }: {
  domain: DraftDomain; downloadUrl: (file: DocumentEvidenceFile) => string;
  submission: Pick<SaleSubmission, "approval" | "evidence">; language: Language; busy: boolean;
  onApprove?: (invoiceId: number) => void; onRevoke?: (reason: string) => void;
}) {
  const d = draftLabels[language];
  const heading = useId();
  const invoices = submission.evidence.files.filter(file => file.kind === "INVOICE");
  const [invoiceId, setInvoiceId] = useState(invoices.length === 1 ? String(invoices[0].id) : "");
  const [reason, setReason] = useState("");
  const approval = submission.approval;
  const invoice = invoices.find(file => file.id === (approval?.invoice_id ?? Number(invoiceId)));
  if (!approval && !onApprove) return null;

  return <section className="commercial-approval" data-approved={!!approval} aria-labelledby={heading}>
    <h4 id={heading}>{domain === "purchases" ? d.purchaseApproval : d.commercialApproval}</h4>
    {approval ? <>
      <dl className="commercial-approval-facts">
        <div><dt>{d.approvedBy}</dt><dd><bdi>{approval.approved_by}</bdi></dd></div>
        <div><dt>{d.approvedOn}</dt><dd><time dateTime={approval.approved_at}>
          <bdi>{displayDraftDate(approval.approved_at, language)}</bdi>
        </time></dd></div>
        {invoice && <div><dt>{d.approvalInvoice}</dt><dd>
          <a href={downloadUrl(invoice)} download><bdi>{invoice.filename}</bdi></a>
        </dd></div>}
      </dl>
      {onRevoke && <details className="commercial-revocation">
        <summary>{d.revokeApproval}</summary>
        <form className="commercial-approval-form" onSubmit={event => {
          event.preventDefault();
          if (reason.trim() && !busy) onRevoke(reason.trim());
        }}>
          <label>{d.revokeReason}<textarea name="revoke_approval_reason" style={fieldStyle} dir="auto" rows={3}
            maxLength={500} required value={reason} onChange={event => setReason(event.target.value)} disabled={busy} /></label>
          <Button type="submit" disabled={busy || !reason.trim()}>
            {domain === "purchases" ? d.confirmRevokePurchaseApproval : d.confirmRevokeApproval}</Button>
        </form>
      </details>}
    </> : invoices.length === 0 ? <p>{d.approvalNeedsInvoice}</p> :
      <form className="commercial-approval-form" onSubmit={event => {
        event.preventDefault();
        if (invoice && !busy && new FormData(event.currentTarget).get("invoice_matches") === "yes") onApprove?.(invoice.id);
      }}>
        <label>{d.approvalInvoice}<select name="approval_invoice" style={fieldStyle} required disabled={busy}
          value={invoiceId} onChange={event => setInvoiceId(event.target.value)}>
          {invoices.length > 1 && <option value="">{d.selectApprovalInvoice}</option>}
          {invoices.map(file => <option key={file.id} value={file.id}>{file.filename}</option>)}
        </select></label>
        {invoice && <a href={downloadUrl(invoice)} download
          aria-label={d.downloadEvidence + " " + invoice.filename}>{d.downloadEvidence}</a>}
        <label className="commercial-approval-check"><input type="checkbox" name="invoice_matches" value="yes"
          required disabled={busy || !invoice} />{domain === "purchases" ? d.confirmPurchaseInvoiceMatches : d.confirmInvoiceMatches}</label>
        <Button type="submit" disabled={busy || !invoice}>{domain === "purchases" ? d.approvePurchase : d.approveSale}</Button>
      </form>}
  </section>;
}
