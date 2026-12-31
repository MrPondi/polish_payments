# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Frappe/ERPNext app (`polish_payments`, requires `erpnext` and `woocommerce_conduit`) that finds out which Sales Orders of the WooCommerce shop have been paid, by asking the payment processors, books their Payment Entries, makes their Sales Invoices, and makes a proforma for every bank transfer order. It never charges a customer: the shop's own plugins do that.

The repo root is the app dir; the Python package is the nested `polish_payments/`, and the Frappe module `polish_payments/polish_payments/` ("Polish Payments") holds the doctypes.

[ROADMAP.md](ROADMAP.md) is the plan of what is still to be built (PKO's bank statements, Credit Agricole, fiscal receipts), with the design each part follows. Add a gap or follow-up you come across there, a choice the user has to make under its Open questions, and remove an entry in the commit that does it.

## Development setup

The bench is a frappe_docker devcontainer: `/home/dev/workspace/frappe_docker` on the host is `/workspace` in the containers, the bench its `development/frappe-bench`. Edit from the host, where git is; bench, Python and Frappe run only in the container `frappe_docker_devcontainer-frappe-1`. `development/start-frappe.sh` starts the containers and `bench start` (log: `frappe-bench/logs/bench-start.log`).

The bench's site, `development.localhost`, is a test site, not production: it may be migrated and written to, and its jobs and buttons may be run. It has `integrations_live` on (below), with read-only shop keys. Tests run on a throwaway site. Put no customer, account number or tax ID from it in code, docs or commits.

woocommerce_conduit's [CLAUDE.md](../woocommerce_conduit/CLAUDE.md) describes the sync this app builds on: read its parts on the Order Import, the order lock and the flags before changing how a Sales Order is picked, booked or invoiced.

## Commands

From the bench root in the container:

```bash
docker exec -u frappe -w /workspace/development/frappe-bench frappe_docker_devcontainer-frappe-1 bash -lc '<bench command>'

bench --site <test site> migrate                       # after doctype JSON, custom field, card or workspace changes
bench --site <test site> run-tests --app polish_payments
bench --site <test site> run-tests --module polish_payments.tasks.test_invoices
bench build --app polish_payments
```

`bench start`'s worker keeps the code it started with: restart it after changing code a job runs.

Lint, in the app dir: `pre-commit run --all-files` (ruff, prettier, eslint; it checks only files git tracks, so `git add` new ones first). Python: tabs, double quotes, line length 110.

CI runs the tests on a fresh site through conduit's shared workflows, and Frappe's Semgrep rules and pip-audit. The live tests (Przelewy24's sandbox) run only by hand and weekly, as development/CLAUDE.md says.

## Safety rules

- **`integrations_live`**, the switch every app of the bench shares, is conduit's (`woocommerce_conduit.integrations`): on only when the site's own `site_config.json` says so, so a restored or copied site never calls a real service. Every call out checks it (`live.py`): the client refuses, the jobs skip, the buttons say why. Nothing in the app ever sets it. Conduit's own wrappers let tests through; this app's don't, so a test sets it with `tests.fixtures.set_integrations_live`.
- **Tests never reach a service.** They mock the client (`przelewy24.check.get_client`) or give it an `httpx.MockTransport`; under `frappe.in_test` the client refuses any other request. Only the live tests reach a sandbox, and never production; everything else asks production only, and no setting changes that.
- **Tests send no email**: patch the sends. Patch `frappe.log_error` too: Error Log is a MyISAM table, so its rows outlive the rollback.
- **Credentials** are Password fields of a provider's settings doctype, read with `get_password`, never in code, site config or an Integration Request.

## Architecture

### Who says an order is paid

- **Only the party that holds the money**: a processor's API, or (planned) the bank statement. Never WooCommerce: `date_paid` and the statuses are set by its plugins and by people.
- **The processors are trusted**: once one says paid, the Payment Entry goes into its clearing account at once. Nothing waits for the money to reach the bank, and their payouts are never used to find orders.
- **`on-hold` is a person's stop**, never a wait for payment: unpaid orders come `pending`. An order on hold is still booked, as a payment is a fact, and is invoiced once a person releases it.
- **Which orders are the app's is said by the Payment Method Map** of Polish Payments Settings: (shop, gateway id) → Mode of Payment. A gateway without one is left alone. The map is this app's; conduit only keeps the gateway's id on the Sales Order (`woocommerce_payment_method_id`). Never pick orders by `woocommerce_payment_method`: it is the title, which people rename and two gateways may share.
- **The shop is read through conduit only** (`check_payments.load_orders`, `fetch_payment_methods`), so its keys stay there. The hourly check reads an order's gateway again from the shop, as it may have changed since the last pull.
- **What a WooCommerce Order Import made is a person's, for good** (`booking.is_imported`, by the import's log, which stays): the old program invoiced those orders, so the app doesn't book or invoice them, nor make their proformas. `frappe.flags.woocommerce_order_import` is set only while an import runs.

### Booking (`booking.py`, `transactions.py`)

- **Every booking goes through `book_advance_payment`**, which looks its transaction id up first among the `reference_no` of the Payment Entries that aren't cancelled (`find_booked_payment`) and books nothing twice. That is what makes every run safe to repeat, and a payment a person booked with the processor's id respected.
- **What doesn't add up isn't booked**: another amount or currency, an unknown status, an order something else pays already. It becomes a Needs Review Payment Confirmation, for a person. Don't relax a check to make one pass.
- **Everything about one order runs under conduit's lock of it** (`order_lock`), which commits once it holds the lock and before it lets go: MariaDB's REPEATABLE READ would otherwise show the order as it was before the wait, and a payment another check booked meanwhile would be booked twice. A pull may cancel, close or amend the Sales Order meanwhile, and must see the payment. So read nothing you act on before the lock.
- **Roll an attempt back only with `transactions.savepoint`.** `frappe.db.rollback(save_point=)` alone undoes the writes but not what was queued for the commit: ksef_bridge would send an invoice that was rolled back, whose number the next one takes.
- Jobs get names, not documents, run on `long`, enqueued with `job_id` + `deduplicate`, and check first that their Sales Order is still submitted (`is_submitted`): it may have been cancelled or deleted since.
- A Payment Entry is dated when the money moved, not today.

### Processors (`processors.py`, `przelewy24/`, `tasks/check_payments.py`)

- A processor is a package with a client and a `check(sales_order, wc_order) -> CheckResult`, a Single settings doctype and an entry in `processors.PROCESSORS`. Picking orders, booking, retries, outages and the Payment Confirmation are shared. A provider's configuration lives in its settings doctype, one per provider, linked on the workspace's Providers card.
- **An order a processor can't answer about never stops the others** (the owner's rule). Its client raises one of three errors: `ProcessorError` (busy, failing, unreachable: logged, asked again next run), `ProcessorUnavailable` (refused credentials or account, or calls not allowed: stops the run), `UnexpectedAnswer` (may be the order's fault). `check_payments.Outages` stops asking after 3 failures in a row, and parks an order with an unexpected answer (flagged Request Failed, not asked again until a person marks it) only when the processor answered another order of the run properly: when a proxy answers everything with an error page, nothing is parked.
- HTTP is `httpx`'s. When a request is sent again is conduit's rule (`retries.py`).
- Przelewy24 is polled: a transaction has one notification URL, and the shop's plugin has it.
- The Check Payments button is on Przelewy24 Settings, kept off the Sales Order on purpose.

### Proformas (`tasks/proformas.py`, `proforma_print.py`)

- ERPNext's own Proforma Invoice, made when a bank transfer order's Sales Order is submitted, once; a person makes another from the Sales Order. Its number, which the customer writes in the transfer's title, is what the statement import will find the order by. The shop's old proforma plugin has numbers of its own: never match on them.
- Made again when the lines change, or when the Customer becomes a company in place (conduit's `woocommerce_buyer_changed`), cancelled when the unpaid order is; **a paid order's proforma stays**, as the customer paid on its number, and the order's cancel is refused until a person settles the payment.
- An amended order gets a new proforma with a new number, which the owner accepts.
- Emailed only while `email_customers` is ticked, the site has a default outgoing Email Account and emails aren't muted. The sweep makes a missing one only within 7 days, so ticking `make_proformas` doesn't email the customers of past weeks.

### Invoices (`tasks/invoices.py`, `sales_invoice.py`)

- **An invoice's number is final and the numbering gapless**: ksef_bridge sends ERPNext's document name as the legal number, and a draft takes its number when first saved. So the app inserts and submits in one transaction and never leaves a Sales Invoice a draft. An issued invoice is only ever corrected, never cancelled.
- **Only an order the app booked, paid in full, is invoiced** (`is_paid_by_app`). One paid by hand is left to people. The Sales Order's `on_change` queues the job, as ERPNext writes `advance_paid` and conduit the status with `db_set`.
- **A wrong buyer goes to KSeF**, so the job leaves to a person an order with an open finance flag of conduit's (`has_open_finance_issue`), and one whose Customer's tax ID isn't the one it was placed with, either way round. Conduit's other flags (the courier's phone number) don't hold it: the owner's decision.
- **The invoice's `tax_id` says company or consumer.** ERPNext fetches it from the Customer on every save: never write it.
- **Every Sales Invoice is dated when submitted**, a person's too: invoices aren't backdated since KSeF. Not an Order Import's, a Data Import's or an opening one.
- **The switch `print_receipts_before_invoices`** (off by default; ksef_bridge reads it by this name): while it is on, a consumer's order waits for its fiscal receipt, whose printing isn't built, so it isn't invoiced. It goes on before ksef_bridge's `send_to_ksef` and off after it, or a consumer's invoice would be sent without a receipt; that field is read softly (`get_companies_sending_to_ksef`), as neither app requires the other.
- **The `fiscal_printer` hook's shape** is in ROADMAP.md, copied in posnet_connector's ROADMAP.md: change both together.
- The invoice is made inside conduit's `without_item_price_writes`: its rates are what the customer paid, and ERPNext would write them as the Items' prices, which conduit sends to the shop.

### The daily sweep (`tasks/sweep.py`)

It retries what the app can (invoices, missing proformas, confirmations a person has paid by hand since) and lists the rest for a person.

- A risen total and a refund after booking are **only flagged** on the Payment Confirmation. A refund holds the invoice until a person marks it dealt with.
- **Refunded and Total Rose together** is one `issue` that counts as both, and each is marked apart (`refund_checked_on`, `issue_checked_on`), so the sweep never undoes a person's mark. The stored message is never parsed back.
- Refunds are asked about before invoices are retried, so an order just refunded isn't invoiced.
- `get_stuck_payments`, `get_state` and `STATES`, and the Number Cards by name (Paid Orders Not Invoiced, Totals Risen After Payment, Refunds After Booking, Payments to Review, Refused Payments, Unpaid Bank Transfers) are read by prestige_garden: keep them.
- A Custom Number Card needs the `document_type` its reader may read, as Frappe hides it from everyone but System Managers otherwise.

### Set-up (`install.py`, `custom_fields.py`)

`set_up` runs on install and after every migrate. What a person may choose (Modes of Payment, clearing accounts, print format, number format) is made only when missing. What the shop's invoices depend on (no rounded total, VAT included in the shops' tax templates, invoices taking their orders' advances) is set again each time. The Modes of Payment are made before install too, as the settings' defaults link to them. Custom fields on ERPNext's doctypes go in `custom_fields.py`, not in fixtures.

`company_registry.look_up` answers conduit's hook: GUS REGON when Polish Payments Settings has its key, else the VAT white list. GUS's test service answers scrambled data.

## Gotchas

- **PDFs need a `host_name` wkhtmltopdf can reach**: Frappe links the print CSS by the site's URL. In developer mode give it a port (`https://…:443`), or `get_url` adds the web server's. Tests patch `ProformaInvoice.generate_and_attach_pdf` and check the HTML.
- **Przelewy24's API** (`https://developers.przelewy24.pl/yaml/en_documentation_1.0.yaml`) wants Basic auth `posId:reportKey` (the report key, not the CRC key). Amounts are in grosze, `fee` as a string; dates are `YYYYMMDDHHMM` in Poland's time, whatever the spec's examples show. Status 0 is no payment, 1 advance, 2 paid, 3 returned.
- Integration Requests are written with `frappe.deferred_insert`: they show in the list up to 15 minutes later.
- After editing a doctype's JSON, make its types block again with `TypeExporter(frappe.get_doc("DocType", name)).export_types()` (`frappe.types.exporter`) rather than by hand.
- `IntegrationTestCase` rolls back after a class, not after each test: tests take a savepoint in `setUp`. A doctype's test module sets `IGNORE_TEST_RECORD_DEPENDENCIES`, or Frappe makes the linked doctypes' test records, which clash with ERPNext's. Never import `erpnext.tests.utils`: it commits ERPNext's test records.
- The tests book on a company, shop and orders of their own (`tests/fixtures.py`), inside the transaction. They need a site whose setup wizard is done.

## Shared notes

Rules shared by every app of this bench (new sites, live tests) are in `/home/dev/workspace/frappe_docker/development/CLAUDE.md`. A worktree doesn't load them by itself: read that file before starting.
