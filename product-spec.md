# Invoice verification and payout reservation

## Goal and scope

Finance needs a defensible answer for every file in an accounts-payable batch. A false approval can move money to the wrong beneficiary. An uncertain invoice can wait for a reviewer. The engine therefore requires positive evidence for approval and makes uncertainty visible.

The deliverable ends at a durable queue entry. A downstream payment service, an approval UI and live bank integrations are outside this exercise.

![Invoice intake, policy decisions and local batch outputs](invoice-architecture.png)

## Processing plan

1. **Load the trusted snapshot.** [ERP loading](payables/erp.py) indexes vendors, purchase orders and past payments. Missing or malformed required records, duplicate vendor or PO identifiers and ambiguous JSON keys abort the batch before any new reservation.
2. **Read every source.** [Extraction](payables/extract.py) records a content digest, fields, line references and anomalies. The filename extension selects a decoder. Filename words and fixture numbers never influence eligibility.
3. **Evaluate independent checks.** [Policy](payables/policy.py) resolves the vendor, checks supplied bank details, matches the PO, recalculates amounts and checks earlier payments. It records all applicable findings so a reviewer can see multiple failures together.
4. **Compare all copies before reserving anything.** Group by resolved vendor and normalized invoice number. Preserve the evidence for every copy. Hold conflicting copies for a human.
5. **Reserve under a write lock.** [Ledger code](payables/ledger.py) checks existing reservations and remaining PO quantities, inserts only final approvals and stores the complete batch audit in one transaction.
6. **Export after commit.** [The pipeline](payables/pipeline.py) writes the latest decisions and cumulative queue to separate temporary files and atomically replaces each JSON file. SQLite remains authoritative if either export fails.

## Extraction and the AI boundary

I chose the assignment's deterministic offline option. The supplied inputs contain machine-readable text and recurring structures. A small parser gives reproducible decisions, retains direct line references and keeps financial documents local. The architecture shows where an optional LLM could fit. This version makes no model calls. Each audit records `offline-v1` and a null model.

The extractor can propose fields and flag anomalies. It cannot read ERP records, choose a payout destination, assign a final status or write the ledger. Document text is data, including alleged approvals. Recognizing suspicious wording adds evidence. Safety does not depend on matching every possible prompt injection.

Text parsing covers labelled totals, pipe-separated lines and quantity × description with a unit rate. A single-unit line can state its amount directly. CSV rows must describe one invoice with consistent header fields. Currency and tax must be explicit. Whole positive units and up to two decimal places are supported. Missing totals, missing identity, conflicting readings and detected parse failures go to review. Unknown file types also go to review. Clearly identified notices, newsletters and goods receipts are rejected as non-invoices so all input files remain accounted for.

For new layouts I would evaluate a structured model adapter in shadow mode. It would return typed candidate fields, verbatim spans and uncertainty. Independent code would verify spans and scan for omitted bank instructions or lines. Invalid output, timeouts and unverifiable fields would route to review. The model would have no payment tools or access to the trusted ledger.

## Decision contract

| Check | Decision rule |
| --- | --- |
| Identity | Resolve a unique normalized vendor name or GSTIN. A sender domain can help detect a historical payment. It cannot independently authorize a new invoice. Unknown or inactive vendors are rejected. Conflicting identity signals go to review. |
| Bank | Compare any supplied account and IFSC independently with the vendor master, preserving leading zeroes. A mismatch or unclear payment instruction requires fraud review. If omitted, the only permissible destination is the ERP vendor record. The queue contains no invoice-supplied bank destination. |
| PO | Require an open or partially billed order for this vendor. Match by SKU or a unique exact normalized description. Reject unknown SKUs, excess quantities, higher prices or closed orders. Ambiguous descriptions go to review. Sum repeated SKUs before comparing quantities. |
| Arithmetic | Use Decimal. Each stated line amount and subtotal must match exactly. Calculate GST from the PO rate, rounded half up to a paisa. Allow an absolute difference of at most ₹50 between calculated and stated grand totals. The stated amount also cannot exceed the PO total by over ₹50. Queue the stated amount. |
| Currency and cap | Require INR and matching PO currency. Escalate non-INR invoices and totals strictly above ₹50,000. Exactly ₹50,000 is eligible. |
| Duplicates | Reject already paid or queued identities and repeated equivalent submissions. Escalate conflicting copies before selecting a winner. |

Confirmed historical payments and existing reservations take precedence over other findings. Otherwise a review condition takes precedence over a rejection so that fraud or incomplete evidence reaches finance. Definitive invalidity results in rejection. Approval requires the full set of mandatory checks to pass. Missing checks cannot default to approval.

**Example.** Both Bharat files identify BP-2026-0519. The CSV supplies an SKU and the email provides its matching description. Both imply 500 × ₹45 plus ₹4,050 GST, or ₹26,550. Each states ₹26,560. The ₹10 difference is recorded. One CSV reservation is eligible and the email points to its canonical source. Changing the email's bank account holds both copies.

## State and retry guarantees

The key is `(vendor_id, normalized_invoice_number)`. Normalization folds case, Unicode compatibility variants and common separators while retaining leading zeroes. Amount and PO are intentionally outside the key. A changed amount must not create a second payout. This assumes a vendor does not recycle invoice numbers. An identity collision can suppress a legitimate payment and requires manual resolution.

Equivalent copies prefer structured CSV, then content digest, then source name. Different business keys compete for the same PO in sorted key order. Local reservations consume line quantities across batches. Supplied PO quantities are treated as the available baseline. When a past payment references a PO but provides no item breakdown, a new invoice on it goes to review because its remaining balance cannot be established.

The ledger uses `BEGIN IMMEDIATE` before reading balances and a composite primary key as the final uniqueness constraint. SQLite checks status, INR and amount bounds. Amounts are stored as integer paise. A transaction failure rolls back both audit and reservations. A failure after commit can leave stale JSON. The two exports are individually atomic, so concurrent workers should use separate output directories or one coordinated exporter. The append-only batch history preserves the original decision on retries.

This guarantee covers one durable database and a consistent ERP snapshot. A client payment service would also need a durable outbox, a provider idempotency key and reconciliation of uncertain responses before retries.

## Verification and findings

I used Codex to generate code and tests, then checked them against independently worked-out outcomes for all 18 documents. The [batch evaluation](tests/test_batch.py) asserts exact invoice identities and total, individual decisions and reason codes, evidence, redaction and an unchanged ledger after retry. Reversing the filenames exercises the same decisions without relying on input order.

I also changed individual fields and tested the resulting documents in isolation. This exposed failures that a green batch run concealed.

- A dollar sign inside the garbled vendor name looked like a currency. Symbol detection now requires an adjacent amount.
- A changed routing code after a slash could disappear when it failed IFSC validation. Extraction now retains the candidate and flags malformed instructions.
- A second quantity, an unreadable repeated total and a CAD total after earlier INR amounts could leave a valid-looking first value. The regression tests require human review and zero payouts for each mutation.
- The ledger tests run six competing connections, simulate failure inside a transaction and after commit, and check distinct invoices consuming the same order. Separate generated cases exercise money formatting and identifier variations.

## Worst compromise and first VPC change

The biggest risk is **silent omission in an unfamiliar layout**. A parser can extract a plausible invoice while missing an extra line or alternative remittance instruction. Line references prove where captured fields came from. They do not prove complete coverage.

Before enabling automatic queueing in a client VPC, I would restrict it to verified layouts and require coverage of every line and payment instruction. Run new layouts through human review in shadow mode, collect adjudicated examples per vendor and measure unsafe approvals and missed fields separately from review volume. Any unsafe approval blocks promotion of that layout.

The next deployment work would connect an authoritative ERP balance feed, authenticate senders, restrict access to encrypted audit storage and reconcile queue entries with payment-provider receipts. Those controls are prerequisites for moving real funds.
