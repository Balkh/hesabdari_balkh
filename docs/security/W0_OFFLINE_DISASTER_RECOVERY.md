# Offline disaster recovery — ODR candidate

Status: engineering candidate, not operational authorization. No actual owner keys, physical media, database or recovery device were accessed. Preserve existing W0 acceptance baseline e076b678fd842f0a88f21da26e34303335b5712f and CI 45901831568.

## Threat model and limits

- An independently held, cryptographically random 256-bit recovery secret (64 hexadecimal characters) encrypts a small versioned HBR1 envelope using AES-256-GCM, a random 96-bit nonce and domain-separated authenticated header. This is a random key, NOT a human password; syntax cannot prove entropy. Use an owner-approved offline random generator or password manager on a trusted device. No recovery secret is accepted in argv, environment or logs by production commands.
- One bundle covers one explicit historical backup AES key ID and checkpoint Ed25519 public-key ID. Maintain a bundle and independently recorded PUBLIC SHA-256 fingerprint for every retained key pair. The public fingerprint is checked out of band; never trust a fingerprint from the untrusted manifest or bundle itself.
- No signing private key, MFA encryption key, Django signing secret, emergency owner key, password or session data is escrowed. The recovery provider has no active/signing methods. Replacement-device signing rotation, employee MFA re-enrollment and GM recovery are separate existing or future owner-approved workflows. No account activation or database installation is implemented here.
- A stolen bundle plus its recovery secret can decrypt backups covered by that key; keep bundle, recovery secret and backup on distinct owner-controlled offline custody locations. Loss of all copies means loss of access. No automatic export, retention deletion, schedule, or vault import. Python process memory cannot guarantee secure zeroization; encrypted workspace/disk and trusted OS remain required.

## Owner-only issuance on source

From the actual source installation, locally and interactively, use manage.py create_backup_recovery_bundle --destination ABSOLUTE_EXTERNAL_PATH --encryption-id ID --signing-id ID with the normal authorized settings. The command checks physical/local console policy, current singleton GM emergency owner key (not consumed), independent secret and confirmation, configured key provider, schema and full chain; writes only an exclusive encrypted artifact and audits its digest. No keys are printed; the public fingerprint and artifact digest are safe to record out of band. If audit commit fails after publication, retain artifact securely and investigate; no success claim. Use explicit retained historical IDs, never silently fall back to current IDs.

## Clean-room disposable verification

Use a clean trusted checkout of the compatible verifier, an encrypted temporary workspace and a local interactive terminal. From backend, with DJANGO_SETTINGS_MODULE unset, run python -m security.offline_recovery_cli --vendor sqlite --backup PATH --checkpoint PATH --bundle PATH --trusted-public-sha256 PUBLIC_FINGERPRINT. For PostgreSQL use --vendor postgresql --isolated-postgres --pg-port PORT --pg-user ROLE on an isolated loopback-only recovery instance, not a production server. Enter recovery secret and isolated PostgreSQL password interactively. The standalone process uses Django dummy ORM backend; it does not query an ERP account or use source credentials. Explicit engine matching, pinned public trust, authenticated bundle, signed manifest, ciphertext digest, authenticated decrypt, disposable restore, full chain/guards and cleanup are mandatory. PostgreSQL dumps execute database objects; only restore authenticated trusted backups in a restricted isolated instance. Physical isolation and role permissions must be verified by owner, not assumed by flags.

Successful verification does not install the restored DB or create a GM session. Never point the tool at production infrastructure, never overwrite a live database, never treat temporary files as securely erased. A separate activation and disaster recovery drill must establish account recovery, new vault provisioning, preserved financial balances, new signing authority, replacement-device operational acceptance and RPO/RTO. Actual deployment topology, two independent backup media, key custody, retention/scheduling and recovery location remain owner decisions.

## Tests and evidence

Targeted suite covers envelope roundtrip, no signing-private read, wrong recovery secret/pin, tamper/truncation, key reuse, collision, owner authorization denial, and real fresh-process disposable restore on both engines with dummy ORM and 125.50 AFN journal reconciliation. CI uses synthetic data and test-only secrets. Actual execution pending. No merge/freeze/deployment authorization.


## ODR-03B preparation — owner issuance and restored GM evidence candidate

New tests use a real disposable singleton GM and emergency owner-key row; mock only local console and prompt/provider boundary. Require independent durable transaction for issuing a recovery bundle; no success before commit. On actual audit-head failure after INSERT, preserve the encrypted artifact, reject success, refuse overwrite, verify rollback and unchanged owner authorization. New CLI subprocess test uses actual main/crypto/restore with simulated local console and secure input, including nonlocal and wrong-secret denial. New real disposable-restore test executes existing GM emergency recovery with distinct synthetic replacement MFA key on the restored database only, verifies old key cannot decrypt, forces audit-head failure and rollback, retries and checks old owner key/session retired, new MFA and password, preserved singleton/financial rows and audit chain, source unchanged. These are test-only operations on disposable restored DBs, not an activation mechanism. Execution pending.

Critical activation prerequisites: new device Django signing key; globally revoke all historical login sessions and assess stale Django session rows; employee MFA keys are not in escrow and require authorized re-enrollment without disabling required policy; ensure old source stays offline, prevent split-brain, and assess owner-key rollback if the chosen backup predates rotation/consumption (latest independent trust/checkpoint and documented owner approval required). New Windows vault provisioning currently uses fixed backup/signing IDs: distinct replacement-device keys require nonambiguous identifiers and separately recorded public trust, do not overwrite or silently substitute historical keys. Define staging/activation boundaries and reconciliation of full business aggregates before publishing any recovered database. No live DB activation command, credential bypass, automatic retention or deployment is authorized here. 


## Final recovery groundwork candidate — unique key generations and independent manifest selection

Fresh Windows vault provisioning uses random 128-bit suffixes on MFA, backup encryption and checkpoint signing key IDs. Existing vault reads still resolve their stored IDs, including legacy fixed IDs; provisioning refuses existing or partial vaults. Active pointers are reserved before new key material is written so an interrupted process leaves a detectable partial vault; no automatic overwrite or repair. Use only a clean authorized Windows account/device with the normal provisioning commands, never a live source vault. Historical backup decryption and public verification still use the separate recovery bundle for their exact historical IDs; new vault keys are not substitutes.

Record the exact **backup checkpoint SHA-256** returned by successful backup issuance independently of the backup, bundle and public-key fingerprint, as the owner-selected recovery point. The disposable offline CLI accepts `--trusted-checkpoint-sha256` and checks the same bytes it authenticates, rejecting mismatched signed older manifests before decryption. Without this independent pin the CLI remains a disposable verification tool and explicitly reports that freshness is unverified. A matching pin proves selection, not that the chosen backup is the latest or that its GM emergency key was not later revoked. A future activation gate must require independent current owner-controlled evidence, reject unresolved rollback, and require explicit source-device isolation. Do not derive this pin from the candidate manifest during recovery. No activation command, credential bypass or automatic restore publication is added here.

New tests cover distinct real Windows vault generations, legacy reads/no-overwrite, valid signed old-manifest rejection, malformed selection pins and CLI integration. Execution pending. Global session retirement, employee MFA re-enrollment, comprehensive reconciliation, fail-closed activation and physical owner acceptance remain open.

If rollback cleanup itself fails, retain active pointer records for detection and refuse further provisioning; manual inspection of the protected vault is required. A Windows test injects both a provisioning write failure and a cleanup failure.


## Recovery readiness report — read-only engineering candidate

Add `--readiness-report` to the standalone disposable recovery CLI together with the independently recorded `--trusted-checkpoint-sha256`. The tool checks all POSTED/REVERSED journal totals against their one-sided lines, verifies stock movement direction and running quantities in posting ID order per product/warehouse, and checks existing party ledger attribution account/status. It reports counts only (including idempotency records, cash-account masters, historical registry/Django sessions, MFA devices/policies, unused recovery codes and owner-key rows); no personal details, financial line contents or credentials are printed. The report does not assert cash balances, inventory valuation, all subsidiary ledger completeness, full source-to-restore reconciliation, current owner-key validity, or authorization to activate. Missing or inconsistent data blocks the readiness report without mutating or repairing anything. SQLite numeric representation can limit exact stored-decimal verification; discrepancies require investigation, never automatic rounding correction.

### Owner-controlled recovery decision checklist (not an activation command)

1. Keep source device and any copies offline and under owner custody; do not allow concurrent writers. If isolation is uncertain, do not resume business operations. Software on one offline device cannot prove another is off.
2. Select the latest independently recorded successful backup/manifest digest and trusted public fingerprint; account for any later emergency-owner-key rotation or consumption. If independent freshness evidence is missing, stop. A valid old signature is insufficient.
3. Verify a disposable restore with the readiness report in isolated storage. Investigate every mismatch; compare actual trial balance per currency, party balances, warehouse stock and valuation, cash/payment balances, allocations and open documents against independently retained business reports. No automatic correction.
4. Keep recovered database unpublished. New Windows vault provisioning must be on the dedicated replacement OS identity. Do not overwrite historical keys, disable required MFA, reuse old Django signing secrets, or use old recovery codes to evade owner-approved re-enrollment. Global session revocation and secure employee MFA recovery are still engineering blockers.
5. Record actual media custody, backup schedule/retention, recovery-point/time objectives and physical replacement-device drill with owner approval. No production publication until all engineering and operational gates pass. No automatic retention deletion.

Tests: extend real offline CLI recovery on both database engines to check the report with two stock movements and historical session fixtures, and add signed-but-inconsistent journal rejection/cleanup. Actual CI pending. No new dependencies, migrations, services, production database publication or change to normal financial operations.


## Replacement identity staging candidate

The local-only internal service `security.replacement_identity` prepares credentials inside an explicitly isolated, unpublished database. It requires the dedicated staging process flag, local console, explicit source-isolation attestation, independently authenticated expected audit chain and independently recorded latest owner-key row ID, plus the existing raw owner key. It refuses historical MFA key IDs and an outer transaction. GM recovery, global registry session retirement, removal of historical Django session rows, retirement of all old non-GM MFA devices/codes and aggregate audit evidence commit together. Required employee MFA policies and roles are unchanged; required employees cannot log in until re-enrolled. Employee re-enrollment requires fresh recovered GM password/TOTP, employee password and new TOTP, a previously retired device and no live sessions. No API or production command exposes these internal primitives. Real disposable restore test exercises this candidate on both engines, including failed independent prerequisites, audit rollback, source unchanged, wrong employee password and replay denial. Console and key-provider boundaries remain synthetic.

This does not establish that the source is physically offline, that independently supplied owner/checkpoint evidence is current, or that the restored database is authorized for activation. BasicAuthentication compatibility for non-MFA staff remains the frozen contract. A staging orchestrator and physical owner acceptance are still required; never point these services at the live ERP. Full external business report reconciliation, staging publication, custody and recovery drill remain open. CI pending; no release, merge, freeze or production activation.


## Replacement financial report candidate

The unpublished staging service `collect_replacement_financial_report` is read-only, requires the existing isolated/local staging boundary, a verified GM preparation marker, no sessions, and intact audit trigger schema. It derives trial and account totals per transaction currency (legacy unknown stays separate), party balances and the existing party-ledger reconciliation control, and stock quantities plus the existing canonical AVCO including landed-cost layers. The rounded AVCO extension is explicitly NOT the exact carrying basis or a GL valuation reconciliation. Cash/bank GL accounts are included in account balances; physical cash master balances are not implemented in the existing domain. The report does not print credentials or names; local party/product/warehouse IDs and balances are sensitive business data and must remain under owner custody.

An optional complete same-schema independently retained report can be compared exactly; a mismatch fails without changing financial data. Passing a report generated from the restored copy itself does not establish independent evidence. The extended real disposable restore test uses two currencies, party attribution, cash GL and stock with independently specified fixture expectations, checks exact match and mismatch denial and unchanged financial history. This is not an operator-facing source-report generator, complete document/stock valuation tie-out, or publication command. Production orchestrator, actual independent comparison and physical isolation/acceptance remain gates. CI pending. No migrations, libraries, background work or changes to normal accounting paths.

### Source evidence and warehouse controls (report v3)

At the source console, pause business writes for the backup interval. Run
`python manage.py recovery_financial_digest --actor-username GM_NAME --record-source`.
Retain the printed SHA-256 independently with the corresponding signed manifest
digest, date, and current owner-key record. Use the same software revision on
both machines. A digest from a later business day cannot establish the earlier
recovery point. The digest covers per-currency balances, warehouse valuation,
and ordered concrete fields of business models, including drafts, posted
documents, allocations and reversals. Collection reads a consistent database
snapshot and runs only on demand.

After identity preparation, at the isolated staging console run
`python manage.py recovery_financial_digest --actor-username GM_NAME --compare-isolated-replacement SOURCE_SHA256`.
A mismatch, unknown journal currency, incomplete party attribution, or
unresolved warehouse comparison stops this check. Warehouse values use the
unrounded canonical replay basis, summed per account and rounded once to AFN
cents. Foreign-currency warehouse entries use the journal's historical conversion
to AFN. Missing exchange evidence, fractional-cent allocations on partial
journal lines, remapped accounts, absent mappings and unresolved negative
costs require review. A warehouse comparison excludes
goods still in transit. Matching documents establish preservation across the
restore. The physical cash count, bank confirmation, source isolation,
authority/freshness and final publication decision still require separate evidence.

For cash and bank acceptance append `--cash-bank-evidence PATH.csv` to the
replacement comparison. The UTF-8 header is `account_code,currency,balance`.
For 1110 use independently counted cash across tills. For 1120 use reconciled
bank statement totals as of the selected point, including documented timing
items. Provide one signed decimal balance per account and currency. Missing
ledger rows in the evidence, duplicate controls and amount differences fail.
Retain the original till counts, statements and reconciliations separately.
The ERP currently has no independent per-till ledger. Comparing the totals
cannot detect offsetting differences between two tills in the same currency.

### Snapshot-bound financial evidence (engineering candidate)

For recovery acceptance candidates, use the existing source backup command with
`--include-financial-digest` from the local console. This opt-in mode derives
and signs the V3 financial report SHA-256 and schema in the very same manifest
as the encrypted artifact digest. SQLite holds an IMMEDIATE transaction while
the separate read-only backup connection copies the committed database;
PostgreSQL exports the report's repeatable-read snapshot and passes it to
pg_dump. The existing audit-chain before/after check remains mandatory. No
reporting overhead is added to ordinary backup or accounting paths.

Independently retain the printed source financial digest, schema and exact
checkpoint SHA-256 together, under owner custody, only after successful backup
issuance. Use the independently pinned checkpoint during disposable recovery
verification. The signed financial fields are metadata, not by themselves proof
of reconciliation: the prepared replacement report must still match the
independently retained digest, pass all controls, and use the same schema.
The separate legacy source digest command remains diagnostic; it does not
provide snapshot binding. Old backups without signed financial evidence remain
verifiable for disposable recovery, but do not satisfy the new bound-evidence
requirement for future activation. No activation mechanism or physical-custody
proof is added. Real dual-engine recovery test extended; CI pending.

### Strict bound financial comparison (engineering candidate)

After the independently pinned disposable verification and identity preparation,
use `recovery_financial_digest --actor-username GM_NAME --accept-bound-replacement SOURCE_SHA256 --checkpoint PATH --trusted-checkpoint-sha256 CHECKPOINT_SHA256 --trusted-public-sha256 PUBLIC_SHA256`.
All three digests must come from independent owner custody. The command verifies
the exact signed manifest and public-key fingerprint without importing a private
key, checks the selected chain against the single verified preparation marker,
then compares the report schema and digest and enforces warehouse and party
controls. Old preparation markers without the selected checkpoint are ineligible
for this strict mode. Never derive the pins from the restored database or from
an untrusted manifest. The earlier comparison command is diagnostic only.
Cash/bank external evidence, source isolation, current owner authority, transit
and operational reconciliation, and physical acceptance remain separate gates.
No publication or activation is implemented. The extended dual-engine restore
test interleaves a real independent writer after report creation; SQLite must
exclude it and PostgreSQL must retain the exported snapshot despite its commit.
Signed malformed, wrong-schema and wrong-chain evidence must fail. CI pending.
