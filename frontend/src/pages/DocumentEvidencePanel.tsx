import { useId, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import {
  documentEvidenceLimits, type DocumentEvidence, type DocumentEvidenceFile, type DocumentEvidenceKind, type DocumentEvidenceState,
} from "../services/draftApi";
import { fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";

export function EvidenceStatus({ state, language, pendingLabel }: { state: DocumentEvidenceState; language: Language; pendingLabel?: string }) {
  const d = draftLabels[language];
  return <span className="document-state" data-tone={state === "PENDING_EVIDENCE" ? "draft" : "done"}>
    {state === "PENDING_EVIDENCE" ? pendingLabel ?? d.pendingEvidence : d.invoiceAttached}
  </span>;
}

export function DocumentEvidencePanel({ evidence, language, downloadUrl, purchase = false, historical = false, busy, onAttach }: {
  evidence: DocumentEvidence; language: Language; downloadUrl: (file: DocumentEvidenceFile) => string;
  purchase?: boolean; historical?: boolean; busy: boolean;
  onAttach?: (kind: DocumentEvidenceKind, file: File) => void;
}) {
  const d = draftLabels[language];
  const heading = useId();
  const hint = useId();
  const [fileName, setFileName] = useState("");
  const full = evidence.files.length >= documentEvidenceLimits.files;
  const pending = evidence.state === "PENDING_EVIDENCE";
  const invoice = purchase ? d.supplierInvoice : d.invoice;
  const optionalKind = purchase ? "WAREHOUSE_RECEIPT" : "SUPPORTING";
  const optionalLabel = purchase ? d.warehouseReceipt : d.otherEvidence;
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en", { maximumFractionDigits: 1 });

  return <section className="sale-evidence" aria-labelledby={heading} data-pending={pending && !historical}>
    <div className="sale-evidence-heading">
      <h4 id={heading}>{historical ? d.returnedEvidence : purchase ? d.purchaseEvidence : d.evidence}</h4>
      {!historical && <EvidenceStatus state={evidence.state} language={language}
        pendingLabel={purchase ? d.pendingPurchaseEvidence : undefined} />}
    </div>
    {evidence.files.length > 0 && <ul className="sale-evidence-files">
      {evidence.files.map(file => <li key={file.id}>
        <div className="sale-evidence-name">
          <bdi>{file.filename}</bdi>
          <small>{file.kind === "INVOICE" ? invoice : optionalLabel} · <bdi>{
            file.size_bytes < 1024 ? number.format(file.size_bytes) + " " + d.evidenceBytes :
              number.format(file.size_bytes / 1024) + " " + d.evidenceKib
          }</bdi> · <time dateTime={file.uploaded_at}><bdi>{displayDraftDate(file.uploaded_at, language)}</bdi></time></small>
        </div>
        <a href={downloadUrl(file)} download aria-label={d.downloadEvidence + " " + file.filename}>
          {d.downloadEvidence}
        </a>
      </li>)}
    </ul>}
    {onAttach && (full ? <p className="sale-evidence-hint">{d.evidenceFull}</p> :
      <form className="sale-evidence-form" onSubmit={event => {
        event.preventDefault();
        const data = new FormData(event.currentTarget);
        const kind = data.get("kind"), file = data.get("file");
        if (!busy && (kind === "INVOICE" || kind === optionalKind) && file instanceof File) onAttach(kind, file);
      }}>
        <label>{d.evidenceCategory}<select name="kind" style={fieldStyle} disabled={busy}>
          <option value="INVOICE">{purchase ? invoice + " · " + d.required : invoice}</option>
          <option value={optionalKind} disabled={pending && evidence.files.length === documentEvidenceLimits.files - 1}>
            {purchase ? optionalLabel + " · " + d.optional : optionalLabel}
          </option>
        </select></label>
        <label>{d.evidenceFile}
          <span className="sale-evidence-file-control" style={fieldStyle}>
            <span className="sale-evidence-file-button" aria-hidden="true">{d.chooseEvidenceFile}</span>
            <bdi aria-hidden="true">{fileName || d.noEvidenceFile}</bdi>
            <input type="file" name="file" accept=".pdf,.png,.jpg,.jpeg" required disabled={busy}
              aria-describedby={hint} onChange={event => setFileName(event.target.files?.[0]?.name ?? "")} />
          </span>
        </label>
        <Button type="submit" disabled={busy}>{d.attachEvidence}</Button>
        <p className="sale-evidence-hint" id={hint}>{d.evidenceHint}</p>
      </form>)}
  </section>;
}
