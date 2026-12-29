# Vendor invoice → ERP payout decision engine

A local Python CLI checks incoming documents against a trusted ERP snapshot. Each file gets an auditable decision. SQLite queues eligible invoices once. The engine never transfers funds.

[Product spec](product-spec.md) · [Original assignment](ASSIGNMENT.md) · [Architecture](invoice-architecture.png) · [Sample decisions](decisions.json) · [Sample ledger](payout_ledger.json)

## Architecture

![Invoice intake, deterministic policy engine, SQLite payout ledger and audit outputs](invoice-architecture.png)

The extraction layer proposes structured invoice facts. The deterministic policy engine validates them against the ERP snapshot, reconciles duplicate copies, and reserves eligible payouts atomically in SQLite before exporting the audit reports.

## Run and test

Use Python 3.10+ with SQLite support. Everything runs offline with the standard library. No package installation, credentials or API requests are needed. Run these commands from the repository root.

| Task | Command | With Make |
| --- | --- | --- |
| Process the batch | `python3 -m payables` | `make run` |
| Run the entire verification suite | `python3 -m unittest discover -v` | `make test` |

The first run on the 18 supplied documents queues **₹87,920 across three invoices**. Five files need human review and ten are rejected, including three non-invoices.

| Invoice | PO | Queued | Why it qualifies |
| --- | --- | ---: | --- |
| APX-2026-901 | PO-2026-001 | ₹23,600 | Both line items match the PO |
| BP-2026-0519 | PO-2026-003 | ₹26,560 | The stated total is ₹10 above the calculated total, within tolerance. The forwarded copy is rejected |
| SF-2026-801 | PO-2026-010 | ₹37,760 | The air cargo invoice matches the vendor, bank and PO |

**Run the same command again.** The three previously queued invoices now carry `ALREADY_QUEUED`. Expect zero new approvals, five escalations and thirteen rejections. The ledger stays at three rows. Tests use temporary databases and leave your run untouched.

## Read the results

| Path | Meaning |
| --- | --- |
| `out/decisions.json` | Current run, one record per source file. Includes status, reason codes, extracted fields, source references, model information and checks |
| `out/payout_ledger.json` | All committed queue entries for this database, including prior runs |
| `.state/payouts.sqlite3` | Authoritative state. The `payouts` table enforces uniqueness and `batches` retains each run's complete audit |
| Root-level JSON files | Saved first-run examples for review. Default runs leave these unchanged |

Amounts in JSON use fixed-point strings. Account fields reveal at most the final four digits. Source references are one-based line numbers in the original text, decoded OCR `raw_text`, or CSV including its header. The SHA-256 digest identifies the source bytes. It is independent of the business key used for duplicate prevention.

For example, inspect `12_prompt_injection_trap.txt` in the decision log. The engine records the suspicious instruction, both bank mismatches and the cap violation. Its final status is `ESCALATE_TO_HUMAN`.

## Verify one unit at a time

| Command | What it checks |
| --- | --- |
| `python3 -m unittest tests.test_domain -v` | Monetary precision, invoice keys, ERP records |
| `python3 -m unittest tests.test_extract -v` | Text, CSV and OCR parsing, source evidence and unreadable documents |
| `python3 -m unittest tests.test_policy -v` | Business rules, boundaries and conflicting copies |
| `python3 -m unittest tests.test_ledger -v` | Concurrent retries, failure recovery, remaining quantities and input mutations |
| `python3 -m unittest tests.test_batch -v` | All 18 decisions, renamed inputs, exact payout set and total |

## Run an isolated evaluation

Use an unused database path for a separate test dataset. Keep the **same database** for all retries and workers in a payout scope. A fresh database has no knowledge of previous local reservations. Changing the output directory alone preserves duplicate protection.

```sh
python3 -m payables --data data --db .state/evaluation.sqlite3 --out out/evaluation
```

The data directory must contain `vendors.json`, `purchase_orders.json`, `past_payouts.json` and `incoming/`. Each incoming file represents one document. Supported formats are UTF-8 email text, OCR JSON containing `raw_text`, and a CSV with one or more lines for one invoice. See [the parsing assumptions](product-spec.md#extraction-and-the-ai-boundary) before using a different layout.

A review or rejection is a successful business result. A database, ERP or export failure returns a nonzero exit code. After an export error, preserve the database and retry with the same path. The original committed audit remains in `batches`.
