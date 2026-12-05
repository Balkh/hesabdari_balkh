# D1 — Purchase and Sales API integration readiness

Status: source inspection and proposed integration sequence only. Not implementation, approval, release, or new financial policy.
Inspected source baseline: 7d5eb3c837b51b9a682eb12a0ba7b9f82df356b2 (B2+C1 CI verified). Main remains 6fe053909216d96eb1dedfa8202be2486057d319.

## Preserve existing domain authority

Source files inspected: backend/purchases/models.py, services.py, urls.py; backend/sales/models.py, services.py; backend/security/permissions_catalog.py; OD-1, OD-4, OD-6 and OD-6 Item 2 amendment. Phase 8 final resolution report is historical context, not current implementation status. Models and service entry points now exist. Do not infer complete lifecycle acceptance from their existence or green regression alone.

| Capability | Canonical boundary observed | API/UI readiness |
| --- | --- | --- |
| Purchase draft creation | create_purchase(supplier, purchase_date, currency, warehouse, lines, discount, freight, rate, rate_date, description, delivery_mode, user) | Candidate for a dedicated draft-only API; server computes totals and document number. |
| Purchase draft correction | update_purchase; update_purchase_line | Existing service restricts draft and recalculates; use it, not direct ORM writes. Review stable line linkage/history requirements. |
| Purchase finalization | validate_purchase; post_purchase | Existing posting boundary; do not expose posting without OD-4/OD-6 gate reconciliation. |
| Sale draft creation | create_sale(customer, sale_date, currency, channel, payment_mode, lines, sale_type, rate, rate_date, user) | Candidate for draft-only API. Server owns totals, document number, allocation intents; no final effects. |
| Sale draft edit | No canonical edit_sale entry point identified in inspected services | Do not invent direct ORM patch or silently replace lines. Inspect domain contract and implement bounded gap if approved. |
| Sale finalization | finalize_sale | Existing atomic journal, invoice-time COGS for AVAILABLE and Transit; separate authorization, evidence and workflow gates required. |
| Warehouse release | prepare_warehouse_check, finalize_warehouse_check, cancel_warehouse_check | Separate physical/custody boundary; typed warehouse-scoped operations and evidence required. |
| Future Type-B | OD-1 actual receipt -> allocation -> release authorization -> physical handover | Do not assume complete implementation. Verify source-lot ownership/COGS trigger and unresolved custody/return policies before exposing it. |

## Transport and authorization decisions to preserve

- Purchase model states DRAFT / POSTED; delivery IMMEDIATE / IN_TRANSIT. Sale model states DRAFT / FINALIZED; channels WHOLESALE / RETAIL; payment CASH / CREDIT; sale types AVAILABLE / FUTURE. Do not invent status values at the UI layer or treat these as a complete OD-6 workflow.
- Existing purchase routes only expose landed costs. No mounted ordinary purchase/sale document endpoints at inspected baseline. Use explicit operation registry IDs and existing catalog keys; list/detail require view, creation create, draft modification edit_draft, final posting post. Resolve typed stored targets before authorization. Never accept model names, permissions, owner IDs or audit actors from client input. Enforce strict registered session, CSRF, fail-closed RBAC and minimum projections. Keeper document reads and warehouse scope require separate verified policies; do not expose costs, prices, totals or restricted counterparties to a Keeper.
- sales.document.approve is RESERVED with UNRESOLVED scope in the current catalog; do not activate or bypass it. OD-6 distinguishes persisted draft, submission, review, approval, posting, cancellation and history. OD-4 requires linked evidence, discrepancy resolution, blocked disputed portions and explicitly authorized bounded exceptions. Existing models do not show these additional workflow states. Review exact existing supporting implementation before extending; no claim of whole-repository absence.
- Exact decimal strings at the transport boundary; canonical money/rate/date helpers; no JS financial calculation or client-supplied totals, journal IDs, document numbers, audit actors, approval flags, posting state or stock cost. Persist Gregorian date, centralized Jalali display. Explicit finite list/line bounds and bounded search/pagination; no new business limit without review. No direct deletion of posted records.
- A draft can be incomplete under OD-6, whereas existing create services validate inputs and calculate totals. Document the distinction and decide a compliant persistence path before claiming incomplete-draft acceptance. Do not weaken existing validation or add competing lifecycle engines.

## Proposed implementation gates (separate owner-reviewed increments)

1. Inspect exact service input schemas, permissions and source-dependent scope; currency/reference selectors and read-only document projections. Prove no unauthorized enumeration or financial data leaks. Record unresolved permissions.
2. Draft-only create/list/detail and purchase edit using canonical services; prove no journal, stock or party-ledger effects, rollback, exact decimal preservation, idempotency/duplicate prevention, actor attribution and audit integrity. Sale draft edit only after a canonical service is verified/approved. No posting controls yet.
3. Reconcile OD-4/OD-6 evidence and workflow with document-specific models and approved permissions; separate submit, approval, posting and physical release. Demonstrate deny paths and concurrency before enabling financial actions.
4. End-to-end ordinary Purchase -> inventory -> AVAILABLE Sale -> ledger and custody; returns, GIT and Type-B remain independently bounded. Use both database engines, real browser and source-to-journal reconciliation. Do not rewrite frozen business logic or add hawala.

D1 is an inspection artifact, not evidence of any new runtime behavior. No purchase/sale backend code changed in C2+D1. No merge/freeze/deployment/release authorization.
