import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Link, useParams } from "react-router-dom";
import { ApiRequestError, invalidResponse } from "../services/api";
import {
  approveCommercialDocument, assignDocumentReview, attachPurchaseEvidence, attachSaleEvidence, completeDraftForm, editDraftDocument, getApprovedDocuments,
  cancelApprovedPurchase, getAssignedDocument, getAssignedDocuments, getCancelledPurchases,
  getDraftDocument, getDraftDocuments, getDraftForm, getDraftForms, getPostedDocuments, getSubmittedDocuments,
  postApprovedPurchase, postApprovedSale,
  returnDocumentReview, revokeCommercialDocumentApproval, documentEvidenceLimits, purchaseEvidenceDownloadUrl, saleEvidenceDownloadUrl,
  saveDraftForm, submitDraftForReview,
} from "../services/draftApi";
import type { DocumentFilters, DraftDomain, DraftDocument, PostingAllocation, DocumentEvidenceKind, SavedForm } from "../services/draftApi";
import { postPurchaseRefund, postPurchaseReturn, reversePurchaseRefund, reversePurchaseReturn, type PurchaseRefundInput, type PurchaseReturnInput } from "../services/purchaseReturnsApi";
import { translations, type Language } from "../i18n/translations";
import { draftLabels } from "../i18n/drafts";
import { Button, Card } from "../components";
import { draftReferenceName } from "../components/DraftReferenceDialog";
import { actionsStyle, cellStyle, fieldStyle, helpStyle, noWrapStyle, noticeStyle, stackStyle, tableScrollStyle, tableStyle, toolbarStyle } from "../theme/sharedStyles";
import type { Access } from "./CatalogPage";
import { DraftEditor } from "./DraftEditor";
import { SaleReviewDetails } from "./SaleReviewDetails";
import { PurchaseReturnPanel } from "./PurchaseReturnPanel";
import { EvidenceStatus, DocumentEvidencePanel } from "./DocumentEvidencePanel";
import { ReviewAssignmentPanel } from "./ReviewAssignmentPanel";
import { ReviewReturnAction } from "./ReviewReturnAction";
import { CommercialApprovalPanel } from "./CommercialApprovalPanel";
import { PurchasePostingPanel } from "./PurchasePostingPanel";
import { PurchaseCancellationPanel } from "./PurchaseCancellationPanel";
import { displayDraftDate, draftChanges, draftIsComplete, draftPayload, readDraftValues } from "./draftForm";
import type { DraftValues } from "./draftForm";

const size = 25;
const denied = (error: unknown) => error instanceof ApiRequestError && [401, 403].includes(error.status);
type Payload = ReturnType<typeof draftPayload>;
type Loaded =
  | { kind: "forms"; value: Awaited<ReturnType<typeof getDraftForms>> }
  | { kind: "documents" | "submitted" | "approved" | "posted" | "cancelled"; value: Awaited<ReturnType<typeof getDraftDocuments>> };
type OriginOf = { saleId: number; revision: number };
type Editor =
  | { kind: "form"; saved?: Pick<SavedForm, "id" | "revision" | "can_edit" | "can_complete" | "references">;
      values: DraftValues; baseline: Payload; originOf?: OriginOf }
  | { kind: "document"; document: DraftDocument; values: DraftValues | null; baseline: Payload };
type Notice = "physicalPurchaseReturnSaved" | "physicalPurchaseReturnInvalid" | "purchaseReturnPeriod" |
  "purchaseReturnReversalSaved" | "purchaseReturnReversalInvalid" | "purchaseReturnRefundBlocked" |
  "purchaseRefundReversalSaved" | "purchaseRefundReversalInvalid" | "purchaseRefundPeriod" |
  "purchaseRefundSaved" | "purchaseRefundInvalid" | "purchaseRefundPostingPeriod" |
  "saved" | "completed" | "edited" | "submittedSuccess" | "purchaseSubmitted" | "invalid" | "conflict" | "denied" | "unavailable" |
  "uncertain" | "noChange" | "assignmentSaved" | "assignmentInvalid" | "invalidFilters" | "counterpartyDenied" |
  "returnSaved" | "returnInvalid" | "resubmittedSuccess" | "reviewConflict" | "evidenceSaved" | "evidenceInvalid" |
  "approvalSaved" | "approvalInvalid" | "approvalRevoked" | "revokeInvalid" | "purchaseCancelSaved" | "purchaseCancelInvalid" |
  "postingSaved" | "postingInvalid" | "postingPeriodInvalid" | "postingStockInvalid" | "postingInvoiceInvalid";

function RegisterCell({ label, kind, children }: { label: string; kind?: "identity" | "action"; children: ReactNode }) {
  return <td role="cell" className="register-cell" data-kind={kind} style={cellStyle}>
    <span className="register-cell-label" aria-hidden="true">{label}</span>{children}
  </td>;
}

function DocumentState({ status, language }: { status: DraftDocument["status"]; language: Language }) {
  const d = draftLabels[language];
  const labels = { DRAFT: translations[language].draft, RETURNED: d.returned, SUBMITTED: d.submitted,
    APPROVED: d.commerciallyApproved, FINALIZED: d.financiallyPosted, POSTED: d.financiallyPosted, CANCELLED: d.purchaseCancelled };
  const tone = status === "DRAFT" ? "draft" : status === "RETURNED" || status === "CANCELLED" ? "returned" : "done";
  return <span className="document-state" data-tone={tone}>{labels[status]}</span>;
}

export function DraftRoute({ domain, language, access, assignedOnly = false }: {
  domain: DraftDomain; language: Language; access: Access; assignedOnly?: boolean;
}) {
  const t = translations[language], d = draftLabels[language];
  const { postedId: routeId } = useParams<"postedId">();
  const postedId = routeId === undefined ? undefined : Number(routeId);
  if (access.state === "allowed") {
    if (routeId !== undefined && (!/^[1-9]\d*$/.test(routeId) || !Number.isSafeInteger(postedId))) {
      return <Card><h2>{d[domain]}</h2><p role="alert">{t.unavailable}</p></Card>;
    }
    return <DraftWorkspace key={postedId} domain={domain} language={language} onDenied={access.block}
      assignedOnly={assignedOnly} postedId={postedId} />;
  }
  return <Card><h2>{assignedOnly ? domain === "sales" ? d.mySalesReviews : d.myPurchaseReviews : d[domain]}</h2>
    <p role={access.state === "checking" ? "status" : "alert"}>{
      access.state === "checking" ? t.loading : access.state === "denied" ? t.denied : t.unavailable
    }</p>
    <Button variant="secondary" disabled={access.state === "checking"} onClick={access.refresh}>{t.retry}</Button>
  </Card>;
}

function DraftWorkspace({ domain, language, onDenied, assignedOnly, postedId }: {
  domain: DraftDomain; language: Language; onDenied: () => void; assignedOnly: boolean; postedId?: number;
}) {
  const t = translations[language], d = draftLabels[language];
  const [tab, setTab] = useState<Loaded["kind"]>(assignedOnly ? "submitted" : "forms");
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState<DocumentFilters>({});
  const [canSearchParty, setCanSearchParty] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [list, setList] = useState<Loaded | "error" | null>(null);
  const [editor, setEditor] = useState<Editor | "loading" | null>(postedId === undefined ? null : "loading");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);
  const detailRequest = useRef<AbortController>(null);
  const mutationRequest = useRef<AbortController>(null);
  const retry = useRef<{ signature: string; key: string } | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => () => { detailRequest.current?.abort(); mutationRequest.current?.abort(); }, []);
  useEffect(() => {
    if (postedId !== undefined) return;
    const controller = new AbortController();
    const signal = controller.signal;
    if (tab === "forms") {
      getDraftForms(domain, { page, page_size: size }, signal).then(value => {
        if (!signal.aborted) setList({ kind: "forms", value });
      }).catch(onListError);
    } else {
      const filters = { page, page_size: size, ...query };
      const requests = {
        submitted: () => assignedOnly ? getAssignedDocuments(domain, filters, signal) : getSubmittedDocuments(domain, filters, signal),
        approved: () => getApprovedDocuments(domain, filters, signal),
        posted: () => getPostedDocuments(domain, filters, signal),
        cancelled: () => getCancelledPurchases(filters, signal),
        documents: () => getDraftDocuments(domain, filters, signal),
      };
      const request = requests[tab]();
      request.then(value => {
        if (!signal.aborted) {
          setCanSearchParty(value.canSearchCounterparty);
          setList({ kind: tab, value });
        }
      }).catch(onListError);
    }
    function onListError(error: unknown) {
      if (signal.aborted) return;
      if (tab !== "forms" && query.counterparty && denied(error)) {
        setCanSearchParty(false);
        setNotice("counterpartyDenied");
        setQuery({ ...query, counterparty: undefined });
        setPage(1);
        return;
      }
      if (tab !== "forms" && error instanceof ApiRequestError && error.status === 400) {
        setList("error");
        setNotice("invalidFilters");
        return;
      }
      setEditor(null);
      detailRequest.current?.abort();
      setList("error");
      if (denied(error)) onDenied();
    }
    return () => controller.abort();
  }, [domain, tab, page, query, refresh, onDenied, assignedOnly, postedId]);

  const panel = editor && editor !== "loading" ? editor : null;
  const editorIdentity = panel?.kind === "document" ? "document" + panel.document.id : panel?.kind;
  useEffect(() => { if (editorIdentity) heading.current?.focus(); }, [editorIdentity]);

  function refreshList() {
    setList(null);
    setRefresh(version => version + 1);
  }
  function selectTab(next: Loaded["kind"]) {
    if (next === tab) return;
    setTab(next); setPage(1); setQuery({}); refreshList();
  }
  const formPanel = useCallback((saved: SavedForm, originOf?: OriginOf): Editor => {
    const values = readDraftValues(domain, saved.form);
    return { kind: "form", saved, values, baseline: draftPayload(domain, values), originOf };
  }, [domain]);
  const documentPanel = useCallback((document: DraftDocument): Editor => {
    const fields = document.edit_fields ?? document.review_fields;
    const values = fields ? readDraftValues(domain, fields) : null;
    return { kind: "document", document, values, baseline: values ? draftPayload(domain, values, true) : null };
  }, [domain]);

  const open = useCallback(async (kind: "form" | "document", id: number, originOf?: OriginOf) => {
    if (mutationRequest.current) return;
    detailRequest.current?.abort();
    const controller = new AbortController();
    detailRequest.current = controller;
    setEditor("loading");
    setNotice(null);
    try {
      let next: Editor;
      if (kind === "form") {
        const result = await getDraftForm(domain, id, controller.signal);
        if (originOf) {
          if (!result.completed_at || result.draft_id !== originOf.saleId || result.revision !== originOf.revision) invalidResponse();
          next = formPanel(result, originOf);
        } else next = result.draft_id
          ? documentPanel(await getDraftDocument(domain, result.draft_id, controller.signal)) : formPanel(result);
      } else {
        const entry = await (assignedOnly ? getAssignedDocument(domain, id, controller.signal)
          : getDraftDocument(domain, id, controller.signal));
        if (id === postedId && entry.status !== (domain === "purchases" ? "POSTED" : "FINALIZED")) invalidResponse();
        next = documentPanel(entry);
      }
      if (!controller.signal.aborted) setEditor(next);
    } catch (error) {
      if (!controller.signal.aborted) { setEditor(null); setNotice(denied(error) ? "denied" : "unavailable"); }
    }
  }, [assignedOnly, documentPanel, domain, formPanel, postedId]);
  useEffect(() => {
    if (postedId !== undefined) void open("document", postedId);
  }, [open, postedId]);
  function closeEditor() {
    detailRequest.current?.abort();
    setEditor(null);
  }

  const payload = panel?.values ? draftPayload(domain, panel.values, panel.kind === "document") : null;
  const dirty = JSON.stringify(panel?.baseline) !== JSON.stringify(payload);
  const ready = payload !== null && draftIsComplete(domain, payload);

  async function mutate(signature: string, action: (key: string, signal: AbortSignal) => Promise<void>, invalid: Notice = "invalid") {
    if (mutationRequest.current) return;
    const controller = new AbortController();
    mutationRequest.current = controller;
    const key = retry.current?.signature === signature ? retry.current.key : crypto.randomUUID();
    retry.current = { signature, key };
    setBusy(true);
    setNotice(null);
    try {
      await action(key, controller.signal);
      retry.current = null;
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) { closeEditor(); setNotice("denied"); refreshList(); }
      else if (error instanceof ApiRequestError && [400, 413].includes(error.status)) setNotice(invalid);
      else if (error instanceof ApiRequestError && ["sale_post_period", "purchase_post_period"].includes(error.code)) {
        setNotice("postingPeriodInvalid");
      }
      else if (error instanceof ApiRequestError && error.code === "sale_post_stock") setNotice("postingStockInvalid");
      else if (error instanceof ApiRequestError && ["sale_post_invoice", "purchase_post_invoice"].includes(error.code)) {
        setNotice("postingInvoiceInvalid");
      }
      else if (error instanceof ApiRequestError && error.code === "purchase_post_setup") setNotice("postingInvalid");
      else if (error instanceof ApiRequestError && error.code === "purchase_return_period") setNotice("purchaseReturnPeriod");
      else if (error instanceof ApiRequestError && error.code === "purchase_return_unavailable") setNotice(invalid);
      else if (error instanceof ApiRequestError && error.code === "purchase_return_refunded") setNotice("purchaseReturnRefundBlocked");
      else if (error instanceof ApiRequestError && error.code === "purchase_refund_period") setNotice("purchaseRefundPeriod");
      else if (error instanceof ApiRequestError && error.code === "purchase_refund_post_period") setNotice("purchaseRefundPostingPeriod");
      else if (error instanceof ApiRequestError && error.code === "purchase_refund_unavailable") setNotice(invalid);
      else if (error instanceof ApiRequestError && error.status === 409) {
        setNotice(["sale_review_conflict", "purchase_review_conflict"].includes(error.code) ? "reviewConflict" : "conflict");
      }
      else if (error instanceof ApiRequestError && ["sale_evidence_unavailable", "purchase_invoice_unavailable"].includes(error.code)) {
        setNotice("approvalInvalid");
      }
      else setNotice("uncertain");
    } finally {
      mutationRequest.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  function save() {
    if (!panel || !payload) { setNotice("invalid"); return; }
    if (panel.kind === "form") {
      if (panel.originOf) return;
      const saved = panel.saved;
      if (saved && !dirty) { setNotice("noChange"); return; }
      void mutate(JSON.stringify(["form", saved?.id, saved?.revision, payload]), async (key, signal) => {
        const result = await saveDraftForm(domain, payload, saved, key, signal);
        if (signal.aborted) return;
        setEditor({ ...panel, saved: {
          ...result, can_edit: saved?.can_edit ?? false, can_complete: false, references: saved?.references ?? {},
        }, baseline: payload });
        setNotice("saved");
        refreshList();
        try {
          const latest = await getDraftForm(domain, result.id, signal);
          if (!signal.aborted) setEditor(formPanel(latest));
        } catch (error) {
          if (!signal.aborted && denied(error)) { closeEditor(); setNotice("denied"); }
        }
      });
      return;
    }
    if (!panel.document.edit_fields || !ready || !panel.baseline) { setNotice("invalid"); return; }
    const changes = draftChanges(domain, panel.baseline, payload);
    if (!Object.keys(changes).length) { setNotice("noChange"); return; }
    const { id, returned_review: correction } = panel.document;
    const edit = correction ? { ...changes, correction_version: correction.version } : changes;
    void mutate(JSON.stringify(["document", id, edit]), async (key, signal) => {
      await editDraftDocument(domain, id, edit, key, signal);
      if (signal.aborted) return;
      setEditor({ kind: "document", document: panel.document, values: null, baseline: null });
      setNotice("edited");
      refreshList();
      try {
        const latest = await getDraftDocument(domain, id, signal);
        if (!signal.aborted) setEditor(documentPanel(latest));
      } catch (error) {
        if (!signal.aborted && denied(error)) { closeEditor(); setNotice("denied"); }
      }
    });
  }

  function complete() {
    if (panel?.kind !== "form" || panel.originOf || !panel.saved || !panel.saved.can_complete || dirty || !ready) return;
    const { id, revision } = panel.saved;
    void mutate(JSON.stringify(["complete", id, revision]), async (key, signal) => {
      const documentId = await completeDraftForm(domain, id, revision, key, signal);
      if (signal.aborted) return;
      closeEditor();
      selectTab("documents");
      setNotice("completed");
      try {
        const result = await getDraftDocument(domain, documentId, signal);
        if (!signal.aborted) setEditor(documentPanel(result));
      } catch { /* The documents list remains available after successful creation. */ }
    });
  }

  function submitForReview() {
    if (panel?.kind !== "document" || assignedOnly || dirty || !ready) return;
    const { id, review_version: version, status } = panel.document;
    if (!version) return;
    void mutate(JSON.stringify([domain, "review", id, version]), async (key, signal) => {
      await submitDraftForReview(domain, id, version, key, signal);
      if (signal.aborted) return;
      closeEditor();
      selectTab("submitted");
      setNotice(status === "RETURNED" ? "resubmittedSuccess" : domain === "purchases" ? "purchaseSubmitted" : "submittedSuccess");
      try {
        const result = await getDraftDocument(domain, id, signal);
        if (!signal.aborted) setEditor(documentPanel(result));
      } catch { /* The submitted list remains available after successful submission. */ }
    });
  }

  function updateEditor(values: DraftValues) {
    setEditor(current => current && current !== "loading" ? { ...current, values } : current);
  }

  function assignReviewer(reviewer: string, reason: string) {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, submission: sale, purchase_submission: purchase } = panel.document;
    const submission = domain === "sales" ? sale : purchase;
    if (!submission?.assign_review) return;
    const payload = { reviewer_username: reviewer, reason, version: submission.version,
      previous_assignment_id: submission.assign_review.current?.id ?? null };
    void mutate(JSON.stringify([domain, "assign-review", id, payload]), async (key, signal) => {
      await assignDocumentReview(domain, id, payload, key, signal);
      const latest = await getDraftDocument(domain, id, signal);
      if (signal.aborted) return;
      setEditor(documentPanel(latest));
      setNotice("assignmentSaved");
    }, "assignmentInvalid");
  }

  function returnForCorrection(reason: string) {
    if (panel?.kind !== "document" || !assignedOnly) return;
    const { id, submission: sale, purchase_submission: purchase } = panel.document;
    const submission = domain === "sales" ? sale : purchase;
    if (!submission?.assignment) return;
    const payload = { version: submission.version, assignment_id: submission.assignment.id, reason };
    void mutate(JSON.stringify([domain, "return-review", id, payload]), async (key, signal) => {
      await returnDocumentReview(domain, id, payload, key, signal);
      if (signal.aborted) return;
      closeEditor();
      refreshList();
      setNotice("returnSaved");
    }, "returnInvalid");
  }

  function attachEvidence(kind: DocumentEvidenceKind, file: File) {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, submission, purchase_submission } = panel.document;
    const evidenceSubmission = domain === "purchases" ? purchase_submission : submission;
    if (!evidenceSubmission?.can_attach_evidence) return;
    if (file.size < 1 || file.size > documentEvidenceLimits.bytes) { setNotice("evidenceInvalid"); return; }
    const { version } = evidenceSubmission;
    void mutate(JSON.stringify([domain, "evidence", id, version, kind, file.name, file.size]), async (_, signal) => {
      if (domain === "purchases") await attachPurchaseEvidence(id, version, kind, file, signal);
      else await attachSaleEvidence(id, version, kind, file, signal);
      const latest = await getDraftDocument(domain, id, signal);
      if (signal.aborted) return;
      setEditor(documentPanel(latest));
      refreshList();
      setNotice("evidenceSaved");
    }, "evidenceInvalid");
  }

  async function openAfterDecision(id: number, next: "approved" | "documents" | "posted" | "cancelled",
    notice: "approvalSaved" | "approvalRevoked" | "postingSaved" | "purchaseCancelSaved", signal: AbortSignal) {
    if (signal.aborted) return;
    closeEditor();
    if (tab === next) refreshList();
    else selectTab(next);
    setNotice(notice);
    try {
      const latest = await getDraftDocument(domain, id, signal);
      if (!signal.aborted) setEditor(documentPanel(latest));
    } catch { /* The refreshed register is still available after the decision. */ }
  }

  function approveVersion(invoiceId: number) {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, submission: sale, purchase_submission: purchase } = panel.document;
    const submission = domain === "sales" ? sale : purchase;
    if (!submission?.can_approve) return;
    void mutate(JSON.stringify([domain, "commercial-approve", id, submission.version, invoiceId]), async (key, signal) => {
      await approveCommercialDocument(domain, id, submission.version, invoiceId, key, signal);
      await openAfterDecision(id, "approved", "approvalSaved", signal);
    }, "approvalInvalid");
  }

  function revokeApproval(reason: string) {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, submission: sale, purchase_submission: purchase } = panel.document;
    const submission = domain === "sales" ? sale : purchase;
    if (!submission?.approval || !submission.can_revoke_approval) return;
    const payload = { version: submission.version, approval_id: submission.approval.id, reason };
    void mutate(JSON.stringify([domain, "commercial-revoke", id, payload]), async (key, signal) => {
      await revokeCommercialDocumentApproval(domain, id, payload, key, signal);
      await openAfterDecision(id, "documents", "approvalRevoked", signal);
    }, "revokeInvalid");
  }

  function postSale(allocations: PostingAllocation[]) {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, submission } = panel.document;
    if (!submission?.approval || !submission.can_post) return;
    const payload = { version: submission.version, approval_id: submission.approval.id, allocations };
    void mutate(JSON.stringify(["financial-post", id, payload]), async (key, signal) => {
      await postApprovedSale(id, payload, key, signal);
      await openAfterDecision(id, "posted", "postingSaved", signal);
    }, "postingInvalid");
  }

  function returnPostedPurchase(payload: PurchaseReturnInput, onSaved: () => void) {
    if (panel?.kind !== "document" || domain !== "purchases" || panel.document.status !== "POSTED") return;
    const { id } = panel.document;
    void mutate(JSON.stringify(["purchase-return", id, payload]), async (key, signal) => {
      await postPurchaseReturn(id, payload, key, signal);
      if (signal.aborted) return;
      onSaved();
      setNotice("physicalPurchaseReturnSaved");
    }, "physicalPurchaseReturnInvalid");
  }

  function reversePostedPurchaseReturn(returnId: number, reason: string, onSaved: () => void) {
    if (panel?.kind !== "document" || domain !== "purchases" || panel.document.status !== "POSTED") return;
    const { id } = panel.document;
    void mutate(JSON.stringify(["purchase-return-reversal", id, returnId, reason]), async (key, signal) => {
      await reversePurchaseReturn(id, returnId, reason, key, signal);
      if (signal.aborted) return;
      onSaved();
      setNotice("purchaseReturnReversalSaved");
    }, "purchaseReturnReversalInvalid");
  }

  function reversePostedPurchaseRefund(returnId: number, refundId: number, reason: string, onSaved: () => void) {
    if (panel?.kind !== "document" || domain !== "purchases" || panel.document.status !== "POSTED") return;
    const { id } = panel.document;
    void mutate(JSON.stringify(["purchase-refund-reversal", id, returnId, refundId, reason]), async (key, signal) => {
      await reversePurchaseRefund(id, returnId, refundId, reason, key, signal);
      if (signal.aborted) return;
      onSaved();
      setNotice("purchaseRefundReversalSaved");
    }, "purchaseRefundReversalInvalid");
  }

  function postPostedPurchaseRefund(returnId: number, input: PurchaseRefundInput, onSaved: () => void) {
    if (panel?.kind !== "document" || domain !== "purchases" || panel.document.status !== "POSTED") return;
    const { id } = panel.document;
    void mutate(JSON.stringify(["purchase-refund-post", id, returnId, input]), async (key, signal) => {
      await postPurchaseRefund(id, returnId, input, key, signal);
      if (signal.aborted) return;
      onSaved();
      setNotice("purchaseRefundSaved");
    }, "purchaseRefundInvalid");
  }

  function postPurchase() {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, purchase_submission: submission } = panel.document;
    if (!submission?.can_post || !submission.approval) return;
    const payload = { version: submission.version, approval_id: submission.approval.id };
    void mutate(JSON.stringify(["purchase-post", id, payload]), async (key, signal) => {
      await postApprovedPurchase(id, payload, key, signal);
      await openAfterDecision(id, "posted", "postingSaved", signal);
    }, "postingInvalid");
  }

  function cancelPurchase(reason: string) {
    if (panel?.kind !== "document" || assignedOnly) return;
    const { id, purchase_submission: submission } = panel.document;
    if (!submission?.approval || !submission.can_cancel) return;
    const payload = { version: submission.version, approval_id: submission.approval.id, reason };
    void mutate(JSON.stringify(["purchase-cancel", id, payload]), async (key, signal) => {
      await cancelApprovedPurchase(id, payload, key, signal);
      await openAfterDecision(id, "cancelled", "purchaseCancelSaved", signal);
    }, "purchaseCancelInvalid");
  }

  const canSave = panel?.kind === "form" ? !panel.originOf && (panel.saved?.can_edit ?? true) : !!panel?.document.edit_fields && !!panel.values;
  const noticeText = notice === "denied" ? t.denied : notice === "unavailable" ? t.unavailable :
    notice === "uncertain" ? t.partyUncertain : notice === "noChange" ? t.partyNoChange :
    domain === "purchases" && notice === "returnSaved" ? d.purchaseReturnSaved :
    domain === "purchases" && notice === "resubmittedSuccess" ? d.purchaseResubmitted :
    domain === "purchases" && notice === "approvalInvalid" ? d.purchaseApprovalInvalid :
    domain === "purchases" && notice === "postingSaved" ? d.purchasePostingSaved :
    domain === "purchases" && notice === "postingInvalid" ? d.purchasePostingInvalid :
    domain === "purchases" && notice === "postingPeriodInvalid" ? d.purchasePostingPeriod :
    domain === "purchases" && notice === "postingInvoiceInvalid" ? d.purchasePostingInvoice : notice && d[notice];
  const success = notice === "physicalPurchaseReturnSaved" || notice === "purchaseReturnReversalSaved" ||
    notice === "purchaseRefundSaved" || notice === "purchaseRefundReversalSaved" ||
    notice === "saved" || notice === "completed" || notice === "edited" ||
    notice === "submittedSuccess" || notice === "purchaseSubmitted" || notice === "resubmittedSuccess" || notice === "noChange" ||
    notice === "assignmentSaved" || notice === "returnSaved" || notice === "evidenceSaved" ||
    notice === "approvalSaved" || notice === "approvalRevoked" || notice === "postingSaved" || notice === "purchaseCancelSaved";
  const document = panel?.kind === "document" ? panel.document : undefined;
  const saved = panel?.kind === "form" ? panel.saved : undefined;
  const originOf = panel?.kind === "form" ? panel.originOf : undefined;
  const submission = document?.submission;
  const purchaseSubmission = document?.purchase_submission;
  const returned = document?.returned_review;
  const warehouseId = panel?.values?.header.warehouse;
  const purchaseInTransit = panel?.values?.header.delivery_mode === "IN_TRANSIT";
  const warehouse = document?.references[`warehouse:${warehouseId}`];
  const stages = [
    { id: "forms", label: d.forms }, { id: "documents", label: d.documents }, { id: "submitted", label: d.submitted },
    { id: "approved", label: domain === "sales" ? d.approvedSales : d.approvedPurchases },
    { id: "posted", label: domain === "sales" ? d.postedSales : d.postedPurchases },
    ...(domain === "purchases" ? [{ id: "cancelled", label: d.cancelledPurchases }] as const : []),
  ] as const;
  const count = list && list !== "error" ? new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en").format(list.value.count) : null;
  const dateLabel = language === "fa" ? d.jalaliDate : t.dateGregorian;

  return <div style={stackStyle}>
    <section className="workspace-banner draft-banner architectural-surface">
      <div className="draft-heading"><h2>{assignedOnly ? domain === "sales" ? d.mySalesReviews : d.myPurchaseReviews : d[domain]}</h2>
        {postedId !== undefined && <Link className="party-ledger-source-link" to={`/${domain}`}>{d.closeDetails}</Link>}
        {list && list !== "error" && list.kind === "forms" && list.value.can_create &&
          <Button className="banner-action" disabled={busy} onClick={() => {
            closeEditor(); setNotice(null); setEditor({ kind: "form", values: { header: {}, lines: [] }, baseline: null });
          }}>{d.newForm}</Button>}
      </div>
    </section>
    {postedId === undefined && <Card className="draft-register">
      {!assignedOnly && <div className="draft-stages" role="group" aria-label={t.status}>
        {stages.map(stage => <Button key={stage.id} variant="secondary" aria-pressed={tab === stage.id}
          disabled={busy} onClick={() => selectTab(stage.id)}>{stage.label}</Button>)}
      </div>}
      <div className="register-controls">
        {tab !== "forms" && <form key={tab} className="register-search document-filters" onSubmit={event => {
          event.preventDefault();
          const fields = new FormData(event.currentTarget);
          const read = (name: string) => String(fields.get(name) ?? "").trim();
          setQuery({ q: read("q"), jalali_from: read("jalali_from"), jalali_to: read("jalali_to"),
            counterparty: canSearchParty ? read("counterparty") : "" });
          setNotice(null); setPage(1); refreshList();
        }}>
          <label>{d.searchNumber}<input name="q" style={fieldStyle} maxLength={200} dir="auto" /></label>
          {canSearchParty && <label>{domain === "sales" ? t.customer : t.supplier}
            <input name="counterparty" style={fieldStyle} maxLength={200} dir="auto" /></label>}
          <label>{d.dateFrom}<input name="jalali_from" style={fieldStyle} maxLength={10} placeholder="1405/01/01" dir="ltr" /></label>
          <label>{d.dateTo}<input name="jalali_to" style={fieldStyle} maxLength={10} placeholder="1405/12/29" dir="ltr" /></label>
          <div style={actionsStyle}>
            <Button type="submit" disabled={busy}>{t.search}</Button>
            <Button type="reset" variant="secondary" disabled={busy} onClick={() => {
              setQuery({}); setNotice(null); setPage(1); refreshList();
            }}>{t.resetFilters}</Button>
          </div>
        </form>}
        <div className="register-meta">
          {count !== null && <span>{t.totalRecords} <bdi>{count}</bdi></span>}
          <Button variant="secondary" disabled={busy} onClick={refreshList}>{t.refresh}</Button>
        </div>
      </div>
      {noticeText && notice !== "invalidFilters" && <p className="register-notice" role={success ? "status" : "alert"} style={noticeStyle(success ? "success" : "danger")}>{noticeText}</p>}
      {list === null ? <p className="register-empty" role="status">{t.loading}</p> :
        list === "error" ? <p className="register-empty" role="alert">{notice === "invalidFilters" ? d.invalidFilters : t.unavailable}</p> :
        <>
          {list.value.results.length === 0 ? <p className="register-empty">{t.empty}</p> : <div style={tableScrollStyle}>
            <table role="table" aria-label={stages.find(stage => stage.id === tab)?.label} style={tableStyle}>
            <thead role="rowgroup"><tr role="row">{(list.kind === "forms" ? [d.form, d.updated, t.status, t.details] :
              [t.number, dateLabel, t.currency,
                ...(list.kind === "submitted" ? [d.submittedOn, d.evidence] : list.kind === "approved" ? [d.approvedOn] :
                  list.kind === "posted" ? [d.postedOn] : list.kind === "cancelled" ? [d.cancelledOn] : [t.status]), t.details])
              .map(label => <th key={label} role="columnheader" style={cellStyle} scope="col">{label}</th>)}</tr></thead>
            <tbody role="rowgroup">{list.kind === "forms" ? list.value.results.map(row => <tr key={row.id} role="row">
              <RegisterCell label={d.form} kind="identity"><bdi className="register-id">#{row.id}</bdi></RegisterCell>
              <RegisterCell label={d.updated}><bdi>{displayDraftDate(row.updated_at, language)}</bdi></RegisterCell>
              <RegisterCell label={t.status}><span className="document-state" data-tone={row.completed_at ? "done" : "draft"}>
                {row.completed_at ? d.converted : d.pending}</span></RegisterCell>
              <RegisterCell label={t.details} kind="action"><Button variant="secondary" style={noWrapStyle} disabled={busy}
                onClick={() => void open("form", row.id)} aria-label={d.openForm + " " + row.id}>{d.openForm}</Button></RegisterCell>
            </tr>) : list.value.results.map(row => <tr key={row.id} role="row">
              <RegisterCell label={t.number} kind="identity"><bdi className="register-id" style={noWrapStyle}>{row.document_number}</bdi></RegisterCell>
              <RegisterCell label={dateLabel}><bdi>{displayDraftDate(row.document_date, language)}</bdi></RegisterCell>
              <RegisterCell label={t.currency}><bdi>{row.currency_code}</bdi></RegisterCell>
              {list.kind === "submitted" && <RegisterCell label={d.submittedOn}>
                <bdi>{displayDraftDate(row.submitted_at ?? "", language)}</bdi></RegisterCell>}
              {list.kind === "submitted" && row.evidence_state && <RegisterCell label={d.evidence}>
                <EvidenceStatus state={row.evidence_state} language={language}
                  pendingLabel={domain === "purchases" ? d.pendingPurchaseEvidence : undefined} /></RegisterCell>}
              {list.kind === "approved" && <RegisterCell label={d.approvedOn}>
                <bdi>{displayDraftDate(row.approved_at ?? "", language)}</bdi></RegisterCell>}
              {list.kind === "posted" && <RegisterCell label={d.postedOn}>
                <bdi>{displayDraftDate(row.finalized_at ?? row.posted_at ?? "", language)}</bdi></RegisterCell>}
              {list.kind === "cancelled" && <RegisterCell label={d.cancelledOn}>
                <bdi>{displayDraftDate(row.cancelled_at ?? "", language)}</bdi></RegisterCell>}
              {list.kind === "documents" && <RegisterCell label={t.status}>
                <DocumentState status={row.status} language={language} /></RegisterCell>}
              <RegisterCell label={t.details} kind="action"><Button variant="secondary" style={noWrapStyle} disabled={busy}
                onClick={() => void open("document", row.id)} aria-label={d.openDocument + " " + row.document_number}>{d.openDocument}</Button></RegisterCell>
            </tr>)}</tbody>
          </table></div>}
          {list.value.count > size && <div className="register-pagination" style={actionsStyle}>
            <Button variant="secondary" disabled={busy || page <= 1} onClick={() => { setPage(page - 1); setList(null); }}>{t.previous}</Button>
            <bdi>{page}</bdi>
            <Button variant="secondary" disabled={busy || page >= 100000 || page * size >= list.value.count}
              onClick={() => { setPage(page + 1); setList(null); }}>{t.next}</Button>
          </div>}
        </>}
    </Card>}
    {postedId !== undefined && noticeText && <Card>
      <p role={success ? "status" : "alert"} style={noticeStyle(success ? "success" : "danger")}>{noticeText}</p>
    </Card>}
    {editor === "loading" && <Card><p role="status">{t.loading}</p></Card>}
    {panel && <Card className="draft-editor">
      <div className="editor-heading" style={toolbarStyle}>
        <h3 ref={heading} tabIndex={-1}>{document ? <bdi>{document.document_number}</bdi> :
          saved ? <>{originOf ? d.sourceForm : d.form} <bdi>#{saved.id}</bdi></> : d.newForm}</h3>
        <div style={actionsStyle}>
          {(document || saved) && <Button variant="secondary" disabled={busy} onClick={() => {
            if (document) void open("document", document.id);
            else if (saved) void open("form", saved.id, originOf);
          }}>{d.reload}</Button>}
          {originOf ? <Button variant="secondary" disabled={busy} onClick={() => void open("document", originOf.saleId)}>{d.backToSale}</Button> :
            postedId === undefined && <Button variant="secondary" disabled={busy} onClick={closeEditor}>
              {submission || purchaseSubmission ? d.closeDetails : t.cancel}</Button>}
        </div>
      </div>
      {document && <p className="editor-document-meta">
        <DocumentState status={document.status} language={language} />
        <bdi>{displayDraftDate(document.document_date, language)}</bdi><bdi>{document.currency_code}</bdi>
      </p>}
      {returned && <aside className="review-return-note"
        aria-label={returned.approval_revoked ? d.lastApprovalRevocation : d.lastReturn}>
        <div className="review-return-note-heading">
          <h4>{returned.approval_revoked ? d.lastApprovalRevocation : d.lastReturn}</h4>
          <p><bdi>{returned.reviewer}</bdi> · <time dateTime={returned.returned_at}>
            <bdi>{displayDraftDate(returned.returned_at, language)}</bdi>
          </time></p>
        </div>
        <p dir="auto">{returned.reason}</p>
      </aside>}
      {document && returned && returned.evidence.files.length > 0 &&
        <DocumentEvidencePanel evidence={returned.evidence} language={language} purchase={domain === "purchases"} historical busy={busy}
          downloadUrl={file => domain === "purchases" ? purchaseEvidenceDownloadUrl(document.id, file, false) :
            saleEvidenceDownloadUrl(document.id, file.id, false)} />}
      {domain === "purchases" && document?.status === "POSTED" && !purchaseInTransit && <PurchaseReturnPanel key={`return:${document.id}`}
        purchaseId={document.id} purchaseDate={document.document_date} currency={document.currency_code}
        language={language} busy={busy} onPost={returnPostedPurchase} onReverse={reversePostedPurchaseReturn}
        onPostRefund={postPostedPurchaseRefund} onReverseRefund={reversePostedPurchaseRefund} />}
      {document && purchaseSubmission && <section className="review-trace" aria-label={d.submissionRecord}>
        <h4>{d.submissionRecord}</h4>
        <dl>
          <div><dt>{d.submittedBy}</dt><dd><bdi>{purchaseSubmission.submitted_by}</bdi></dd></div>
          <div><dt>{d.submittedOn}</dt><dd><time dateTime={purchaseSubmission.submitted_at}>
            <bdi>{displayDraftDate(purchaseSubmission.submitted_at, language)}</bdi></time></dd></div>
          <div><dt>{d.total}</dt><dd><bdi>{purchaseSubmission.total} {document?.currency_code}</bdi></dd></div>
        </dl>
        <details><summary>{d.showVersion}</summary><code dir="ltr">{purchaseSubmission.version}</code></details>
        <ReviewAssignmentPanel assignment={purchaseSubmission.assign_review?.current ?? purchaseSubmission.assignment}
          onAssign={purchaseSubmission.assign_review ? assignReviewer : undefined} busy={busy} language={language} />
        {assignedOnly && purchaseSubmission.assignment && <ReviewReturnAction key={purchaseSubmission.assignment.id}
          domain="purchases" language={language} busy={busy} onReturn={returnForCorrection} />}
      </section>}
      {document && purchaseSubmission && <DocumentEvidencePanel purchase
        key={purchaseSubmission.evidence.files[0]?.id ?? purchaseSubmission.version}
        evidence={purchaseSubmission.evidence} language={language} busy={busy}
        downloadUrl={file => purchaseEvidenceDownloadUrl(document.id, file, assignedOnly)}
        onAttach={purchaseSubmission.can_attach_evidence ? attachEvidence : undefined} />}
      {document && purchaseSubmission && <CommercialApprovalPanel domain="purchases"
        key={purchaseSubmission.approval ? `approved:${purchaseSubmission.approval.id}` :
          `invoice:${purchaseSubmission.version}:${purchaseSubmission.evidence.files[0]?.id ?? "empty"}`}
        downloadUrl={file => purchaseEvidenceDownloadUrl(document.id, file, false)}
        submission={purchaseSubmission} language={language} busy={busy}
        onApprove={purchaseSubmission.can_approve ? approveVersion : undefined}
        onRevoke={purchaseSubmission.can_revoke_approval ? revokeApproval : undefined} />}
      {document && purchaseSubmission && <PurchasePostingPanel submission={purchaseSubmission}
        warehouse={warehouse ? draftReferenceName(warehouse, language) : warehouseId} currency={document.currency_code}
        inTransit={purchaseInTransit}
        language={language} busy={busy} onPost={postPurchase} />}
      {document && purchaseSubmission && <PurchaseCancellationPanel key={`cancellation:${purchaseSubmission.version}`}
        submission={purchaseSubmission} language={language} busy={busy} onCancel={cancelPurchase} />}
      {panel.values && (document && submission ?
        <SaleReviewDetails key={submission.version} document={document} submission={submission} values={panel.values} language={language}
          onAssign={assignedOnly ? undefined : assignReviewer} onReturn={assignedOnly ? returnForCorrection : undefined}
          onAttach={submission.can_attach_evidence ? attachEvidence : undefined}
          onApprove={submission.can_approve ? approveVersion : undefined}
          onRevoke={submission.can_revoke_approval ? revokeApproval : undefined}
          onPost={submission.can_post ? postSale : undefined}
          busy={busy} onSource={() => {
          const form = submission.source_form;
          if (form) void open("form", form.id, { saleId: document.id, revision: form.revision });
        }} /> : <DraftEditor domain={domain} language={language} values={panel.values} onChange={updateEditor}
        onSave={save} saveLabel={panel.kind === "form" ? d.saveForm : d.saveDocument} canSave={canSave} busy={busy}
        references={saved?.references ?? document?.references}
        extraActions={<>
          {!originOf && saved?.can_complete && <Button type="button" variant="secondary" disabled={busy || dirty || !ready}
            onClick={complete}>{d.completeForm}</Button>}
          {document?.review_version && <Button type="button" variant="secondary" disabled={busy || dirty || !ready}
            onClick={submitForReview}>{document.status === "RETURNED" ? d.resubmitSale :
              domain === "purchases" ? d.submitPurchase : d.submitSale}</Button>}
        </>} />)}
      {panel.kind === "form" && canSave && (!saved || (saved.can_complete && (dirty || !ready))) &&
        <p style={helpStyle}>{d.saveBeforeComplete}</p>}
      {document?.review_version && dirty && <p style={helpStyle}>{d.saveBeforeReview}</p>}
    </Card>}
  </div>;
}
