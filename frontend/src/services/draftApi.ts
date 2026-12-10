import { getCatalog, getParties, getProducts, invalidResponse, positiveId, post, request, responseRecord } from "./api";

export type DraftDomain = "purchases" | "sales";
type Page<T> = { count: number; results: T[] };
type Query = { page: number; page_size: number; q?: string };
export type DocumentFilters = { q?: string; jalali_from?: string; jalali_to?: string; counterparty?: string };
type DocumentQuery = Query & DocumentFilters;
export type FormSummary = {
  id: number; revision: number; updated_at: string; completed_at: string | null; draft_id: number | null;
};
export type SavedForm = FormSummary & {
  form: Record<string, unknown>; can_edit: boolean; can_complete: boolean; references: Record<string, ReferenceOption>;
};
export type DocumentSummary = {
  id: number; document_number: string; document_date: string; currency_code: string;
  status: "DRAFT" | "SUBMITTED" | "APPROVED" | "RETURNED" | "FINALIZED" | "POSTED" | "CANCELLED";
  submitted_at?: string;
  approved_at?: string;
  finalized_at?: string;
  posted_at?: string;
  cancelled_at?: string;
  evidence_state?: DocumentEvidenceState;
};
export const documentEvidenceLimits = { files: 10, bytes: 5 * 1024 * 1024 };
export type DocumentEvidenceKind = "INVOICE" | "SUPPORTING" | "WAREHOUSE_RECEIPT";
export type DocumentEvidenceState = "PENDING_EVIDENCE" | "INVOICE_ATTACHED";
export type DocumentEvidenceFile = {
  id: number; kind: DocumentEvidenceKind; filename: string; size_bytes: number; uploaded_at: string;
};
export type DocumentEvidence = { version: string; state: DocumentEvidenceState; files: DocumentEvidenceFile[] };
export type ReviewAssignment = { id: number; reviewer: string; assigned_at: string; reason: string };
export type ReviewReturn = {
  version: string; reviewer: string; returned_at: string; reason: string; evidence: DocumentEvidence; approval_revoked: boolean;
};
export type CommercialApproval = { id: number; approved_at: string; approved_by: string; invoice_id: number };
export type PostingAllocation = { line_id: number; warehouse_id: number; quantity: number };
export const maxPostingAllocations = 10_000;
type PostedAllocation = { sale_line_id: number; warehouse_id: number; quantity: number;
  warehouse_name: string; warehouse_name_fa: string; checked_quantity?: number; delivered_quantity?: number };
export type SalePosting = { posted_at: string; journal_number?: string; allocations?: PostedAllocation[] };
export type PurchasePosting = { posted_at: string; posted_by: string; journal_number?: string };
type PurchaseCancellation = { cancelled_at: string; cancelled_by: string; reason: string };
export type WarehouseCheckAllocation = {
  id: number; document_number: string; product_code: string; product_name: string; product_name_fa: string;
  quantity: number; checked_quantity: number;
};
export type WarehouseHandoverCheck = Omit<WarehouseCheckAllocation, "checked_quantity"> & { number: string };
export type SaleSubmission = {
  submitted_at: string; submitted_by: string; version: string;
  subtotal: string; total_discount: string; total: string;
  source_form: { id: number; revision: number } | null;
  assignment?: ReviewAssignment;
  assign_review?: { current: ReviewAssignment | null };
  evidence: DocumentEvidence;
  can_attach_evidence: boolean;
  approval?: CommercialApproval;
  can_approve: boolean;
  can_revoke_approval: boolean;
  can_post: boolean;
  posting?: SalePosting;
};
export type PurchaseSubmission = {
  submitted_at: string; submitted_by: string; version: string;
  subtotal: string; discount: string; freight: string; total: string;
  evidence: DocumentEvidence; can_attach_evidence: boolean;
  assignment?: ReviewAssignment;
  assign_review?: { current: ReviewAssignment | null };
  approval?: CommercialApproval;
  can_approve: boolean;
  can_revoke_approval: boolean;
  can_post: boolean;
  posting?: PurchasePosting;
  can_cancel: boolean;
  cancellation?: PurchaseCancellation;
};
export type DraftDocument = DocumentSummary & {
  edit_fields?: Record<string, unknown>; review_fields?: Record<string, unknown>; review_version?: string;
  submission?: SaleSubmission; purchase_submission?: PurchaseSubmission;
  returned_review?: ReviewReturn; references: Record<string, ReferenceOption>;
};

const paths = { purchases: "/purchases/", sales: "/sales/" };

function objectPath(path: string, id: number): string {
  if (!positiveId(id)) invalidResponse();
  return path + id + "/";
}

function queryString(query: DocumentQuery) {
  const params = new URLSearchParams({ page: String(query.page), page_size: String(query.page_size) });
  if (query.q) params.set("q", query.q);
  if (query.jalali_from) params.set("jalali_from", query.jalali_from);
  if (query.jalali_to) params.set("jalali_to", query.jalali_to);
  if (query.counterparty) params.set("counterparty", query.counterparty);
  return "?" + params.toString();
}

function checkedPage<T>(row: Record<string, unknown>, query: Query, parse: (value: unknown) => T): Page<T> {
  if (typeof row.count !== "number" || !Number.isSafeInteger(row.count) || row.count < 0 ||
      row.page !== query.page || row.page_size !== query.page_size || !Array.isArray(row.results) ||
      row.results.length > query.page_size || row.results.length > row.count) invalidResponse();
  return { count: row.count, results: row.results.map(parse) };
}

function checkedForm(data: unknown): FormSummary {
  const row = responseRecord(data);
  if (!positiveId(row.id) || !positiveId(row.revision) || typeof row.updated_at !== "string" ||
      !(row.completed_at === null || typeof row.completed_at === "string") ||
      !(row.draft_id === null || positiveId(row.draft_id))) invalidResponse();
  return {
    id: row.id, revision: row.revision, updated_at: row.updated_at, completed_at: row.completed_at, draft_id: row.draft_id,
  };
}

function checkedDocument(data: unknown, expectedStatuses?: readonly DocumentSummary["status"][]): DocumentSummary {
  const row = responseRecord(data);
  if (!positiveId(row.id) ||
      (row.status !== "DRAFT" && row.status !== "SUBMITTED" && row.status !== "APPROVED" &&
        row.status !== "RETURNED" && row.status !== "FINALIZED" && row.status !== "POSTED" && row.status !== "CANCELLED") ||
      (expectedStatuses && !expectedStatuses.includes(row.status)) || typeof row.document_number !== "string" ||
      typeof row.document_date !== "string" || typeof row.currency_code !== "string" ||
      (expectedStatuses?.includes("SUBMITTED") && typeof row.submitted_at !== "string") ||
      (expectedStatuses?.includes("APPROVED") &&
        (typeof row.approved_at !== "string" || !Number.isFinite(Date.parse(row.approved_at)))) ||
      (expectedStatuses?.includes("FINALIZED") &&
        (typeof row.finalized_at !== "string" || !Number.isFinite(Date.parse(row.finalized_at)))) ||
      (expectedStatuses?.includes("POSTED") &&
        (typeof row.posted_at !== "string" || !Number.isFinite(Date.parse(row.posted_at)))) ||
      (expectedStatuses?.includes("CANCELLED") &&
        (typeof row.cancelled_at !== "string" || !Number.isFinite(Date.parse(row.cancelled_at)))) ||
      (row.evidence_state !== undefined && !isEvidenceState(row.evidence_state))) invalidResponse();
  return { id: row.id, status: row.status, document_number: row.document_number,
    document_date: row.document_date, currency_code: row.currency_code,
    evidence_state: row.evidence_state,
    approved_at: typeof row.approved_at === "string" ? row.approved_at : undefined,
    finalized_at: typeof row.finalized_at === "string" ? row.finalized_at : undefined,
    posted_at: typeof row.posted_at === "string" ? row.posted_at : undefined,
    cancelled_at: typeof row.cancelled_at === "string" ? row.cancelled_at : undefined,
    submitted_at: typeof row.submitted_at === "string" ? row.submitted_at : undefined };
}

function isEvidenceState(value: unknown): value is DocumentEvidenceState {
  return value === "PENDING_EVIDENCE" || value === "INVOICE_ATTACHED";
}

function checkedEvidence(data: unknown, version: string, domain: DraftDomain = "sales"): DocumentEvidence {
  const summary = responseRecord(data);
  if (summary.version !== version || !isEvidenceState(summary.state) || !Array.isArray(summary.files) ||
      summary.files.length > documentEvidenceLimits.files) invalidResponse();
  const optionalKind = domain === "purchases" ? "WAREHOUSE_RECEIPT" : "SUPPORTING";
  const files = summary.files.map((value): DocumentEvidenceFile => {
    const row = responseRecord(value);
    if (!positiveId(row.id) || (row.kind !== "INVOICE" && row.kind !== optionalKind) ||
        typeof row.filename !== "string" || !row.filename || row.filename.length > 360 ||
        !positiveId(row.size_bytes) || row.size_bytes > documentEvidenceLimits.bytes || typeof row.uploaded_at !== "string" ||
        !Number.isFinite(Date.parse(row.uploaded_at))) invalidResponse();
    const kind = row.kind === "INVOICE" ? "INVOICE" : optionalKind;
    return { id: row.id, kind, filename: row.filename, size_bytes: row.size_bytes, uploaded_at: row.uploaded_at };
  });
  return { version, state: summary.state, files };
}

function checkedReferences(data: unknown): Record<string, ReferenceOption> {
  if (data === undefined) return {};
  const labels: Record<string, ReferenceOption> = {};
  for (const [key, value] of Object.entries(responseRecord(data))) {
    if (!/^(supplier|customer|warehouse|product|unit):[1-9][0-9]*$/.test(key)) invalidResponse();
    const option = responseRecord(value);
    if (typeof option.value !== "string" || typeof option.name !== "string" || typeof option.name_fa !== "string" ||
        (option.code !== undefined && typeof option.code !== "string")) invalidResponse();
    labels[key] = { value: option.value, name: option.name, name_fa: option.name_fa, code: option.code };
  }
  return labels;
}

function money(value: unknown): value is string {
  return typeof value === "string" && /^-?[0-9]{1,18}\.[0-9]{2}$/.test(value);
}

function checkedPurchaseSubmission(data: unknown, assignedOnly: boolean): PurchaseSubmission {
  const row = responseRecord(data);
  if (typeof row.submitted_at !== "string" || !Number.isFinite(Date.parse(row.submitted_at)) ||
      typeof row.submitted_by !== "string" || !row.submitted_by || row.submitted_by.length > 150 ||
      typeof row.version !== "string" || !/^[0-9a-f]{64}$/.test(row.version) ||
      !money(row.subtotal) || !money(row.discount) || !money(row.freight) || !money(row.total) ||
      typeof row.can_attach_evidence !== "boolean" || typeof row.can_read_evidence !== "boolean") invalidResponse();
  const evidence = checkedEvidence(row.evidence, row.version, "purchases");
  const assignment = row.assignment === undefined ? undefined : checkedAssignment(row.assignment);
  const manage = row.assign_review === undefined ? undefined : responseRecord(row.assign_review);
  if (assignedOnly !== Boolean(assignment) ||
      (assignedOnly && (!row.can_read_evidence || row.can_attach_evidence || manage || row.can_approve)) ||
      (!row.can_read_evidence && (evidence.files.length > 0 || row.can_attach_evidence || row.can_approve)) ||
      (row.can_read_evidence &&
        (evidence.state === "INVOICE_ATTACHED") !== evidence.files.some(file => file.kind === "INVOICE"))) invalidResponse();
  const approval = row.approval === undefined ? undefined : checkedApproval(row.approval, evidence, row.can_read_evidence);
  let posting: PurchasePosting | undefined;
  if (row.posting !== undefined) {
    const value = responseRecord(row.posting);
    if (typeof value.posted_at !== "string" || !Number.isFinite(Date.parse(value.posted_at)) ||
        typeof value.posted_by !== "string" || !value.posted_by || value.posted_by.length > 150 ||
        (value.journal_number !== undefined && (typeof value.journal_number !== "string" ||
          !value.journal_number || value.journal_number.length > 30))) invalidResponse();
    posting = { posted_at: value.posted_at, posted_by: value.posted_by, journal_number: value.journal_number };
  }
  let cancellation: PurchaseCancellation | undefined;
  if (row.cancellation !== undefined) {
    const value = responseRecord(row.cancellation);
    if (typeof value.cancelled_at !== "string" || !Number.isFinite(Date.parse(value.cancelled_at)) ||
        typeof value.cancelled_by !== "string" || !value.cancelled_by || value.cancelled_by.length > 150 ||
        typeof value.reason !== "string" || !value.reason.trim() || value.reason.length > 500) invalidResponse();
    cancellation = { cancelled_at: value.cancelled_at, cancelled_by: value.cancelled_by, reason: value.reason };
  }
  return { submitted_at: row.submitted_at, submitted_by: row.submitted_by, version: row.version,
    subtotal: row.subtotal, discount: row.discount, freight: row.freight, total: row.total,
    evidence, can_attach_evidence: row.can_attach_evidence, assignment, approval,
    can_approve: row.can_approve === true, can_revoke_approval: row.can_revoke_approval === true,
    can_post: row.can_post === true, posting, can_cancel: row.can_cancel === true, cancellation,
    assign_review: manage && { current: manage.current === null ? null : checkedAssignment(manage.current) } };
}

function checkedSubmission(data: unknown): SaleSubmission {
  const row = responseRecord(data);
  if (typeof row.submitted_at !== "string" || !Number.isFinite(Date.parse(row.submitted_at)) ||
      typeof row.submitted_by !== "string" || !row.submitted_by || row.submitted_by.length > 150 ||
      typeof row.version !== "string" || row.version.length !== 64 || !/^[0-9a-f]{64}$/.test(row.version) ||
      !money(row.subtotal) || !money(row.total_discount) || !money(row.total)) invalidResponse();
  let origin: SaleSubmission["source_form"] = null;
  if (row.source_form !== null) {
    const form = responseRecord(row.source_form);
    if (!positiveId(form.id) || !positiveId(form.revision)) invalidResponse();
    origin = { id: form.id, revision: form.revision };
  }
  const assignment = row.assignment === undefined ? undefined : checkedAssignment(row.assignment);
  const manage = row.assign_review === undefined ? undefined : responseRecord(row.assign_review);
  const evidence = checkedEvidence(row.evidence, row.version);
  const approval = row.approval === undefined ? undefined : checkedApproval(row.approval, evidence);
  return { submitted_at: row.submitted_at, submitted_by: row.submitted_by, version: row.version,
    subtotal: row.subtotal, total_discount: row.total_discount, total: row.total, source_form: origin,
    assignment, assign_review: manage && { current: manage.current === null ? null : checkedAssignment(manage.current) },
    evidence, approval, can_attach_evidence: row.can_attach_evidence === true,
    can_approve: row.can_approve === true, can_revoke_approval: row.can_revoke_approval === true,
    can_post: row.can_post === true, posting: row.posting === undefined ? undefined : checkedPosting(row.posting) };
}

function checkedPosting(data: unknown): SalePosting {
  const row = responseRecord(data);
  if (typeof row.posted_at !== "string" || !Number.isFinite(Date.parse(row.posted_at)) ||
      (row.journal_number !== undefined && (typeof row.journal_number !== "string" || !row.journal_number)) ||
      (row.allocations !== undefined && (!Array.isArray(row.allocations) || row.allocations.length > maxPostingAllocations))) {
    invalidResponse();
  }
  const allocations = row.allocations?.map((value): PostedAllocation => {
    const allocation = responseRecord(value);
    if (!positiveId(allocation.sale_line_id) || !positiveId(allocation.warehouse_id) ||
        !positiveId(allocation.quantity) || typeof allocation.warehouse_name !== "string" ||
        typeof allocation.warehouse_name_fa !== "string") invalidResponse();
    const checked = allocation.checked_quantity;
    if (checked !== undefined && (typeof checked !== "number" || !Number.isSafeInteger(checked) ||
        checked < 0 || checked > allocation.quantity)) invalidResponse();
    const delivered = allocation.delivered_quantity;
    if (delivered !== undefined && (typeof delivered !== "number" || !Number.isSafeInteger(delivered) ||
        delivered < 0 || checked === undefined || delivered > checked)) invalidResponse();
    return { sale_line_id: allocation.sale_line_id, warehouse_id: allocation.warehouse_id,
      quantity: allocation.quantity, warehouse_name: allocation.warehouse_name, warehouse_name_fa: allocation.warehouse_name_fa,
      checked_quantity: checked, delivered_quantity: delivered };
  });
  return { posted_at: row.posted_at, journal_number: row.journal_number, allocations };
}

function checkedApproval(data: unknown, evidence: DocumentEvidence, canReadEvidence = true): CommercialApproval {
  const row = responseRecord(data);
  if (!positiveId(row.id) || !positiveId(row.invoice_id) ||
      evidence.state !== "INVOICE_ATTACHED" ||
      (canReadEvidence && !evidence.files.some(file => file.id === row.invoice_id && file.kind === "INVOICE")) ||
      typeof row.approved_by !== "string" || !row.approved_by || row.approved_by.length > 150 ||
      typeof row.approved_at !== "string" || !Number.isFinite(Date.parse(row.approved_at))) invalidResponse();
  return { id: row.id, approved_at: row.approved_at, approved_by: row.approved_by, invoice_id: row.invoice_id };
}

function checkedAssignment(data: unknown): ReviewAssignment {
  const row = responseRecord(data);
  if (!positiveId(row.id) || typeof row.reviewer !== "string" || !row.reviewer || row.reviewer.length > 150 ||
      typeof row.reason !== "string" || !row.reason || row.reason.length > 500 ||
      typeof row.assigned_at !== "string" || !Number.isFinite(Date.parse(row.assigned_at))) invalidResponse();
  return { id: row.id, reviewer: row.reviewer, assigned_at: row.assigned_at, reason: row.reason };
}

function checkedReturn(data: unknown, domain: DraftDomain): ReviewReturn {
  const row = responseRecord(data);
  if (typeof row.version !== "string" || !/^[0-9a-f]{64}$/.test(row.version) ||
      typeof row.reviewer !== "string" || !row.reviewer || row.reviewer.length > 150 ||
      typeof row.reason !== "string" || !row.reason || row.reason.length > 500 ||
      typeof row.returned_at !== "string" || !Number.isFinite(Date.parse(row.returned_at))) invalidResponse();
  return { version: row.version, reviewer: row.reviewer, returned_at: row.returned_at, reason: row.reason,
    evidence: checkedEvidence(row.evidence, row.version, domain), approval_revoked: row.approval_revoked === true };
}

export async function getDraftForms(domain: DraftDomain, query: Query, signal?: AbortSignal) {
  const row = responseRecord(await request(paths[domain] + "draft-forms/" + queryString(query), { signal }));
  return { ...checkedPage(row, query, checkedForm), can_create: row.can_create === true };
}

export async function getDraftForm(domain: DraftDomain, id: number, signal?: AbortSignal): Promise<SavedForm> {
  const row = responseRecord(await request(objectPath(paths[domain] + "draft-forms/", id), { signal }));
  const summary = checkedForm(row);
  if (summary.id !== id) invalidResponse();
  return { ...summary, form: responseRecord(row.form), can_edit: row.can_edit === true, can_complete: row.can_complete === true,
    references: checkedReferences(row.reference_labels) };
}

function documentPage(row: Record<string, unknown>, query: Query, statuses: readonly DocumentSummary["status"][]) {
  if (row.can_search_counterparty !== undefined && typeof row.can_search_counterparty !== "boolean") invalidResponse();
  return { ...checkedPage(row, query, item => {
    const document = checkedDocument(item, statuses);
    if (document.status === "SUBMITTED" && !document.evidence_state) invalidResponse();
    if (["APPROVED", "FINALIZED", "POSTED", "CANCELLED"].includes(document.status) &&
        document.evidence_state !== "INVOICE_ATTACHED") invalidResponse();
    return document;
  }),
    canSearchCounterparty: row.can_search_counterparty === true };
}

export async function getDraftDocuments(domain: DraftDomain, query: DocumentQuery, signal?: AbortSignal) {
  const row = responseRecord(await request(paths[domain] + "drafts/" + queryString(query), { signal }));
  return documentPage(row, query, ["DRAFT", "RETURNED"]);
}

export async function getSubmittedDocuments(domain: DraftDomain, query: DocumentQuery, signal?: AbortSignal) {
  const row = responseRecord(await request(paths[domain] + "submitted/" + queryString(query), { signal }));
  return documentPage(row, query, ["SUBMITTED"]);
}

export async function getApprovedDocuments(domain: DraftDomain, query: DocumentQuery, signal?: AbortSignal) {
  const row = responseRecord(await request(paths[domain] + "approved/" + queryString(query), { signal }));
  return documentPage(row, query, ["APPROVED"]);
}

export async function getPostedDocuments(domain: DraftDomain, query: DocumentQuery, signal?: AbortSignal) {
  const row = responseRecord(await request(paths[domain] + "posted/" + queryString(query), { signal }));
  return documentPage(row, query, [domain === "purchases" ? "POSTED" : "FINALIZED"]);
}

export async function getCancelledPurchases(query: DocumentQuery, signal?: AbortSignal) {
  const row = responseRecord(await request(paths.purchases + "cancelled/" + queryString(query), { signal }));
  return documentPage(row, query, ["CANCELLED"]);
}

export async function getAssignedDocuments(domain: DraftDomain, query: DocumentQuery, signal?: AbortSignal) {
  const row = responseRecord(await request(paths[domain] + "reviews/" + queryString(query), { signal }));
  return documentPage(row, query, ["SUBMITTED"]);
}

function checkedDraftDetail(row: Record<string, unknown>, domain: DraftDomain, id: number,
  expected?: readonly DocumentSummary["status"][], assignedOnly = false): DraftDocument {
  const summary = checkedDocument(row, expected);
  const version = row.review_version;
  const inWorkflow = ["SUBMITTED", "APPROVED", "FINALIZED", "POSTED", "CANCELLED"].includes(summary.status);
  if (summary.id !== id || (version !== undefined &&
      (inWorkflow || typeof version !== "string" || !/^[0-9a-f]{64}$/.test(version)))) invalidResponse();
  if ((inWorkflow && row.edit_fields !== undefined) ||
      (row.submission !== undefined && (!inWorkflow || row.review_fields === undefined))) invalidResponse();
  const returned = row.returned_review === undefined ? undefined : checkedReturn(row.returned_review, domain);
  if ((summary.status === "DRAFT" && returned) ||
      (summary.status === "RETURNED" && (row.edit_fields !== undefined || version) && !returned)) invalidResponse();
  const submission = domain === "sales" && row.submission !== undefined ? checkedSubmission(row.submission) : undefined;
  const purchaseSubmission = domain === "purchases" && row.submission !== undefined
    ? checkedPurchaseSubmission(row.submission, assignedOnly) : undefined;
  if (purchaseSubmission) {
    const afterApproval = ["APPROVED", "POSTED", "CANCELLED"].includes(summary.status);
    if (afterApproval !== Boolean(purchaseSubmission.approval) ||
        (afterApproval && (purchaseSubmission.can_approve || purchaseSubmission.can_attach_evidence || purchaseSubmission.assign_review)) ||
        (summary.status === "POSTED") !== Boolean(purchaseSubmission.posting) ||
        (summary.status === "CANCELLED") !== Boolean(purchaseSubmission.cancellation) ||
        (summary.status !== "APPROVED" &&
          (purchaseSubmission.can_revoke_approval || purchaseSubmission.can_post || purchaseSubmission.can_cancel))) invalidResponse();
  }
  if (submission) {
    const afterApproval = summary.status === "APPROVED" || summary.status === "FINALIZED";
    if (afterApproval !== Boolean(submission.approval) ||
        (afterApproval && (submission.can_approve || submission.can_attach_evidence || submission.assign_review)) ||
        (summary.status === "FINALIZED") !== Boolean(submission.posting) ||
        (summary.status !== "APPROVED" && (submission.can_post || submission.can_revoke_approval))) invalidResponse();
  }
  return { ...summary, review_version: version,
    edit_fields: row.edit_fields === undefined ? undefined : responseRecord(row.edit_fields),
    review_fields: row.review_fields === undefined ? undefined : responseRecord(row.review_fields),
    submission, purchase_submission: purchaseSubmission,
    returned_review: returned,
    references: checkedReferences(row.reference_labels) };
}

export async function getDraftDocument(domain: DraftDomain, id: number, signal?: AbortSignal): Promise<DraftDocument> {
  const row = responseRecord(await request(objectPath(paths[domain] + "drafts/", id), { signal }));
  const document = checkedDraftDetail(row, domain, id);
  if ((domain === "purchases" && document.status === "FINALIZED") ||
      (domain === "sales" && (document.status === "POSTED" || document.status === "CANCELLED"))) invalidResponse();
  return document;
}

export async function getAssignedDocument(domain: DraftDomain, id: number, signal?: AbortSignal): Promise<DraftDocument> {
  const row = responseRecord(await request(objectPath(paths[domain] + "reviews/", id), { signal }));
  const document = checkedDraftDetail(row, domain, id, ["SUBMITTED"], true);
  if (document.returned_review) invalidResponse();
  if (domain === "purchases") {
    if (!document.purchase_submission) invalidResponse();
  } else if (!document.submission?.assignment || document.submission.assign_review || document.submission.source_form ||
      document.submission.can_attach_evidence || document.submission.can_approve) invalidResponse();
  return document;
}

export async function assignDocumentReview(domain: DraftDomain, id: number, payload: {
  version: string; previous_assignment_id: number | null; reviewer_username: string; reason: string;
}, key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "submitted/", id) + "assign-review/",
    payload, signal, "POST", key));
  if (!positiveId(row.id)) invalidResponse();
}

export async function returnDocumentReview(domain: DraftDomain, id: number, payload: {
  version: string; assignment_id: number; reason: string;
}, key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "reviews/", id) + "return/",
    payload, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export async function approveCommercialDocument(domain: DraftDomain, id: number, version: string, invoiceId: number,
  key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "submitted/", id) + "approve/",
    { version, invoice_id: invoiceId, invoice_check: "MATCHED" }, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export async function revokeCommercialDocumentApproval(domain: DraftDomain, id: number,
  payload: { version: string; approval_id: number; reason: string },
  key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "approved/", id) + "revoke/", payload, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export async function postApprovedSale(id: number, payload: {
  version: string; approval_id: number; allocations: PostingAllocation[];
}, key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths.sales + "approved/", id) + "post/", payload, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export async function postApprovedPurchase(id: number, payload: { version: string; approval_id: number },
  key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths.purchases + "approved/", id) + "post/", payload, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export async function cancelApprovedPurchase(id: number, payload: { version: string; approval_id: number; reason: string },
  key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths.purchases + "approved/", id) + "cancel/", payload, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export async function getWarehouseCheckAllocations(warehouseId: number, query: Query, signal: AbortSignal) {
  const path = objectPath(paths.sales + "warehouses/", warehouseId) + "checks/";
  const data = responseRecord(await request(path + queryString(query), { signal }));
  return checkedPage(data, query, (value): WarehouseCheckAllocation => {
    const row = responseRecord(value);
    if (!positiveId(row.id) || !positiveId(row.quantity) || typeof row.checked_quantity !== "number" ||
        !Number.isSafeInteger(row.checked_quantity) || row.checked_quantity < 0 || row.checked_quantity >= row.quantity ||
        typeof row.document_number !== "string" || typeof row.product_code !== "string" ||
        typeof row.product_name !== "string" || typeof row.product_name_fa !== "string") invalidResponse();
    return { id: row.id, document_number: row.document_number, product_code: row.product_code,
      product_name: row.product_name, product_name_fa: row.product_name_fa,
      quantity: row.quantity, checked_quantity: row.checked_quantity };
  });
}

export async function issueWarehouseCheck(warehouseId: number, allocationId: number, quantity: number,
  key: string, signal: AbortSignal) {
  const path = objectPath(paths.sales + "warehouses/", warehouseId) + "checks/";
  const row = responseRecord(await post(path, { allocation_id: allocationId, quantity }, signal, "POST", key));
  if (!positiveId(row.id) || row.quantity !== quantity || typeof row.number !== "string" || !row.number ||
      typeof row.issued_at !== "string" || !Number.isFinite(Date.parse(row.issued_at))) invalidResponse();
  return row.number;
}

export async function getWarehouseHandovers(warehouseId: number, query: Query, signal: AbortSignal) {
  const path = objectPath(paths.sales + "warehouses/", warehouseId) + "handovers/";
  const data = responseRecord(await request(path + queryString(query), { signal }));
  return checkedPage(data, query, (value): WarehouseHandoverCheck => {
    const row = responseRecord(value);
    if (!positiveId(row.id) || !positiveId(row.quantity) || typeof row.number !== "string" || !row.number ||
        typeof row.document_number !== "string" || typeof row.product_code !== "string" ||
        typeof row.product_name !== "string" || typeof row.product_name_fa !== "string") invalidResponse();
    return { id: row.id, number: row.number, document_number: row.document_number, product_code: row.product_code,
      product_name: row.product_name, product_name_fa: row.product_name_fa, quantity: row.quantity };
  });
}

export async function confirmWarehouseHandover(warehouseId: number, checkId: number, key: string, signal: AbortSignal) {
  const path = objectPath(paths.sales + "warehouses/", warehouseId) + "handovers/";
  const row = responseRecord(await post(path, { check_id: checkId, confirmed: true }, signal, "POST", key));
  if (!positiveId(row.id) || typeof row.confirmed_at !== "string" || !Number.isFinite(Date.parse(row.confirmed_at))) {
    invalidResponse();
  }
}

export async function attachSaleEvidence(id: number, version: string, kind: DocumentEvidenceKind, file: File,
  signal: AbortSignal) {
  const form = new FormData();
  form.set("version", version);
  form.set("kind", kind);
  form.set("file", file);
  const row = responseRecord(await post(objectPath(paths.sales + "drafts/", id) + "evidence/", form, signal));
  if (!positiveId(row.id)) invalidResponse();
}

export function saleEvidenceDownloadUrl(saleId: number, evidenceId: number, assignedOnly: boolean) {
  const register = assignedOnly ? "reviews/" : "drafts/";
  return "/api/v1" + objectPath(objectPath(paths.sales + register, saleId) + "evidence/", evidenceId);
}

function purchaseEvidencePath(purchaseId: number, kind: DocumentEvidenceKind, assignedOnly = false) {
  if (kind !== "INVOICE" && kind !== "WAREHOUSE_RECEIPT") invalidResponse();
  const register = assignedOnly ? "reviews/" : "submitted/";
  return objectPath(paths.purchases + register, purchaseId) + (kind === "INVOICE" ? "invoices/" : "receipts/");
}

export async function attachPurchaseEvidence(purchaseId: number, version: string, kind: DocumentEvidenceKind, file: File,
  signal: AbortSignal) {
  const form = new FormData();
  form.set("version", version);
  form.set("file", file);
  const row = responseRecord(await post(purchaseEvidencePath(purchaseId, kind), form, signal));
  if (!positiveId(row.id)) invalidResponse();
}

export function purchaseEvidenceDownloadUrl(purchaseId: number, file: DocumentEvidenceFile, assignedOnly: boolean) {
  return "/api/v1" + objectPath(purchaseEvidencePath(purchaseId, file.kind, assignedOnly), file.id);
}

export async function saveDraftForm(domain: DraftDomain, form: object, existing: { id: number; revision: number } | undefined,
  key: string, signal: AbortSignal) {
  const root = paths[domain] + "draft-forms/";
  const path = existing ? objectPath(root, existing.id) : root;
  const row = responseRecord(await post(path, existing ? { form, revision: existing.revision } : { form },
    signal, existing ? "PUT" : "POST", key));
  if (!positiveId(row.id) || !positiveId(row.revision) || (existing && row.id !== existing.id)) invalidResponse();
  return { id: row.id, revision: row.revision };
}

export async function completeDraftForm(domain: DraftDomain, id: number, revision: number, key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "draft-forms/", id) + "complete/",
    { revision }, signal, "POST", key));
  if (!positiveId(row.id)) invalidResponse();
  return row.id;
}

export async function editDraftDocument(domain: DraftDomain, id: number, changes: object, key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "drafts/", id), changes, signal, "PATCH", key));
  if (row.id !== id) invalidResponse();
}

export async function submitDraftForReview(domain: DraftDomain, id: number, version: string, key: string, signal: AbortSignal) {
  const row = responseRecord(await post(objectPath(paths[domain] + "drafts/", id) + "submit/",
    { version }, signal, "POST", key));
  if (row.id !== id) invalidResponse();
}

export type ReferenceKind = "supplier" | "customer" | "warehouse" | "product" | "unit" | "currency";
export type ReferenceOption = { value: string; name: string; name_fa: string; code?: string; primaryUnit?: string };
export async function getDraftReferences(domain: DraftDomain, kind: ReferenceKind, query: Query, signal: AbortSignal): Promise<Page<ReferenceOption>> {
  const activeQuery = { ...query, active: "true" as const };
  if (kind === "supplier" || kind === "customer") {
    const page = await getParties({ ...activeQuery, role: kind }, signal);
    return { count: page.count, results: page.results.map(row => ({
      value: String(row.id), name: row.name, name_fa: row.name_fa,
    })) };
  }
  if (kind === "product") {
    const page = await getProducts(activeQuery, signal);
    return { count: page.count, results: page.results.map(row => ({
      value: String(row.id), name: row.name, name_fa: row.name_fa, code: row.code,
      primaryUnit: String(row.primary_uom_id),
    })) };
  }
  if (kind === "warehouse" || kind === "unit") {
    const page = await getCatalog(kind === "warehouse" ? "warehouses" : "uom", activeQuery, signal);
    return { count: page.count, results: page.results.map(row => ({
      value: String(row.id), name: row.name, name_fa: row.name_fa,
    })) };
  }
  const row = responseRecord(await request(paths[domain] + "draft-forms/currencies/" + queryString(query), { signal }));
  return checkedPage(row, query, value => {
    const option = responseRecord(value);
    if (typeof option.code !== "string" || typeof option.name !== "string") invalidResponse();
    return { value: option.code, code: option.code, name: option.name, name_fa: "" };
  });
}
