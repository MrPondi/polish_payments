# Roadmap

The implementation plan of polish_payments, by phase, and what is still to be built. Each entry says why it matters and where to start. Priorities follow the one shop it runs for, kosiarkiluba.pl (company Prestige Garden, PLN, Poland only, banking with PKO BP), whose orders come into ERPNext through woocommerce_conduit. When you find something to do later, add it here (see CLAUDE.md), and remove the entry in the commit that does it. Put a choice the user has to make under Open questions.

Built, as CLAUDE.md's Architecture describes it: phase 3's Przelewy24 half (waiting for its credentials, see phase 3), phase 1a (a proforma for every bank transfer order, with its Polish print format), and phase 0 (foundations): woocommerce_conduit as a required app, Polish Payments Settings with its Payment Method Map, the Modes of Payment and clearing accounts made on install and after migrate, Selling Settings' proformas ticked, and the registry of transaction ids (`find_booked_payment`).

The first phases are about the customer's side: what the customer is sent, and what the customer paid. What the processors keep (commissions), and how their payouts reach PKO, come later.

## How the shop is paid

Read from the shop's REST API in December 2026 (its payment gateways, and the last 300 orders):

| Gateway id | Title in the shop | Orders of 300 | What confirms the payment | Handling |
| --- | --- | --- | --- | --- |
| `bacs` | Przelew bankowy | 104 | The transfer on the PKO statement, titled with the proforma's number | Bank Transfer (phases 1, 2) |
| `przelewy24` | Zapłać z Przelewy24 | 92 | Przelewy24's API | Processor (phase 3) |
| `cod` | Zarezerwuj dla siebie robota koszącego (na zamówienie) | 50 | A later transfer; the gateway is disabled now | Bank Transfer (phases 1, 2) |
| `cheque` | Credit Agricole – RATY 0% (and "… formularz ręczny") | 51 | Credit Agricole's API: the loan agreement signed and approved | Processor (phase 3) |
| empty | none: reservations made by `rezerwacja-luba4`, status `przedsprzedaz`, total 0 | 3 | Nothing to pay | Ignore |

**The two processors work alike.** Przelewy24 and Credit Agricole are trusted: once their API says the payment is done (Przelewy24's status 2, Credit Agricole's S60), the order is paid, and its Payment Entry is made into the processor's clearing account. Nothing waits for their money to reach PKO, and their payouts on the PKO statement aren't used to find orders: Przelewy24 keeps the money in the shop's balance and pays it out on request from its panel or monthly, and Credit Agricole pays the day after, one transfer for every customer accepted that day. Those payouts are for later (see Later).

What an order carries for its payment:

- **Przelewy24:** `transaction_id` is empty. The Przelewy24 plugin keeps `_p24_order_session_id` (Przelewy24's `sessionId`, the merchant's id of the transaction, `{wc order id}_{random}`) and `_p24_order_id` (Przelewy24's `orderId`) in the order's `meta_data`.
- **Credit Agricole Raty:** today a renamed `cheque` gateway, with no integration and no meta. Its instructions say "Wyślemy do Ciebie link z formularzem który wypełnisz na stronie banku Credit Agricole": staff make each application link by hand in the bank's panel, typing the WooCommerce order id as the bank's order number. The shop is moving to Credit Agricole's **native WooCommerce integration**: the customer fills in the bank's form at checkout, and the plugin sends the WooCommerce order id as the order number. Either way the bank knows the order by its WooCommerce id, which phase 3 asks it by. Phase 1b (this app making the links) is for the case the native integration doesn't come.
- **Every method:** `date_paid` is set at checkout for some orders still `on-hold`, so it does not mean the money came. Don't book on it.
- **Proformas:** the shop's PDF Invoices plugin makes a proforma for orders today (`_wcpdf_proforma_number` in the meta). It is to be retired once ERPNext sends them, so don't read or match its numbers.

What a Sales Order carries (woocommerce_conduit's custom fields): `woocommerce_server`, `woocommerce_id`, `woocommerce_status`, `woocommerce_payment_method`, and the order's number in `po_no`. `woocommerce_payment_method` is the gateway's **title**, or its id only when the title is too long. Titles are renamed, and two cheque titles name one gateway. Nothing of the payment is on it, the transaction ids and `date_paid` included. This app maps orders by the gateway's **id**, which `woocommerce_payment_method` holds only when the title is too long, so it asks conduit to store the id as well (see Changes asked of woocommerce_conduit); until then it reads `payment_method` from the order. Conduit submits the Sales Order of a `bacs` order when it comes `on-hold` (its default Order Status Map ticks submit and hold).

## One registry of transaction ids

Every payment this app books carries the id of its transaction in the Payment Entry's `reference_no`: the bank's transaction id for a transfer, Przelewy24's `orderId`, Credit Agricole's contract number (`applNumberCA`). Before booking, it looks for a Payment Entry that isn't cancelled with that `reference_no` (compared without spaces and case), and books nothing when there is one.

That is what makes every run idempotent: running one again, or importing an overlapping statement (a daily file and the month's), books only what is missing, and a Payment Entry cancelled later frees its id, so the next run books that payment again. A Payment Entry made by hand with a processor's id (Przelewy24's `orderId`, Credit Agricole's contract number) is respected the same way.

**A transfer booked by hand has no id.** PKO's id is only in the MT940 file: neither iPKO nor its PDF statements show one (checked 2026-12-12), so PKO's published structure is taken at its word. The statement comes a day late, and at the end of a month or a year the accountant books a transfer by hand from what iPKO shows, without the id, to close the month. The import recognises such a Payment Entry through the proforma's Sales Order instead (phase 2, step 2), reconciles its Bank Transaction with it rather than booking the transfer again, and writes the id into it, so from then on it is in the registry like the rest.

## Phase 1: what the customer is sent

Two things go out when a Sales Order comes in, made by a job after commit (by name) when the Sales Order is submitted: a proforma for a bank transfer, and, only if the shop's native Credit Agricole integration doesn't come (1b), an application link for Credit Agricole Raty. Both are emailed to the Sales Order's `contact_email` only while `email_customers` is ticked, and only when the site has a default outgoing Email Account and emails aren't muted (Frappe's `are_emails_muted`). Otherwise they are made and left unsent, and a person can send them from the form. They are meant to go out by themselves in production; on the dev site, which has no Email Account, the switch stays off. A send that fails is logged and doesn't undo what was made.

### 1a. A proforma for every bank transfer order (built)

Built (CLAUDE.md, What the customer is sent): the job on submit, the "Faktura proforma" print format as the default, emailing under the rules above, and the workspace's count of the bank transfers unpaid a week on. Left over:

- **Trying it on the dev site.** A proforma's PDF is made on submit, and wkhtmltopdf can't reach `development.localhost` from the container (CLAUDE.md, Gotchas), so neither the job nor ERPNext's own button can submit one there until the site's `host_name` points at a host the container resolves (Open questions). Order 8761 (`SAL-ORD-2026-00008`) was submitted before the app, so it has none: make it from the Sales Order's Proforma Invoice button to see one.
- **A Sales Order changed after its proforma** (conduit's Update Items, an amendment) gets no new one by itself: a person makes it from the button. Make one automatically if it turns out to happen often, cancelling the old.
- **The print format's look in Polish:** amounts print as the site's number format and currency settings say (`zł 6.699,00` on the dev site); Polish documents write `6 699,00 zł` (Currency PLN's Show Currency Symbol on Right Side, System Settings' number format `# ###,##`). The seller's address prints from the company's Address, which the dev company hasn't got.

### 1b. A Credit Agricole application link for every financing order (on hold)

**On hold** while the shop moves to Credit Agricole's native WooCommerce integration, in which the customer fills in the bank's form at checkout and the plugin sends the WooCommerce order id as `cart.orderNumber`. If that comes, 1b isn't built: no link, no page, no Credit Agricole Application, no email, nothing of ERPNext to publish (the form is posted from the shop's own domain, which is the source URL the bank registers). Phase 3 then asks the bank by the WooCommerce id (Credit Agricole Settings' `order_id_source`), and the whole Credit Agricole path is still automated: application at checkout, status, Payment Entry. The rest of this section is the plan if the native integration doesn't come.

**Why:** Today staff make each application link by hand and type the order's id into it. Made by the app when the order comes in, the customer gets the link at once, and the bank always has the order id phase 3 asks it by. The whole Credit Agricole path is then automated: link, application, status, Payment Entry.

- **Two ways to make the link.** Staff make it today in the bank's partner panel ("platforma kredytowa"), which gives a link of the form `https://ewniosek.credit-agricole.pl/platforma-kredytowa/wniosek?applicationId={uuid}`: the application exists at the bank before the customer opens it, so the link is the bank's own page.
  1. **The panel's way, through an API (preferred).** If the bank offers partners an API that creates such an application from the order's data and answers its `applicationId`, the app calls it when the Sales Order comes in and emails the bank's link. Nothing of ERPNext then has to be public: no page of its own, no source URL to register. None is published (the bank's integration page documents only the form below, and every path under `platforma-kredytowa` answers the panel's own web page), so ask the bank's account manager for it, and for whether applications made that way are found by `getApplicationsStatus` with the order id they were given (see Open questions). Don't call the panel's internal endpoints with staff logins: they are neither documented nor agreed.
  2. **The documented form (fallback).** The rest of this section: the app's own page posts a signed form to eWniosek, which needs that page published.
  Build the link-making behind one function (`make_application_link(sales_order) -> link`), so the way can change without touching the rest: the Credit Agricole Application, the email and the checks are the same either way.
- Credit Agricole's eWniosek takes an application as a browser **POST** (`https://ewniosek.credit-agricole.pl/eWniosek/simulator_u.jsp`, form-encoded UTF-8), not as an API call that returns a link. So the link is the app's own: a guest page served by this app (say `/raty?t={token}`), at the public address of Credit Agricole Settings, that renders the signed form and submits it at once, taking the customer to the bank. It is one self-contained HTML page (inline script, no Frappe assets, no login), so it can be published on its own (see below). The parameters: `PARAM_TYPE` `RAT`, `PARAM_PROFILE` (the shop's `posId`), `POST_ATTR` `1`, `email.address`, `cart.orderNumber` (the order id, up to 30 characters), `PARAM_CREDIT_AMOUNT` (dot decimals), `PARAM_AUTH` `1` (SHA-256), `randomizer` (fresh each time), `PARAM_HASH`, optional `offerId` (the shop's 0% offer), and the lines as `cart.itemNameN` (up to 40 characters), `cart.itemQtyN` (integers, 99 at most in all), `cart.itemPriceN`.
- **The hash** is made on the server, never in the page's script: SHA-256 of `PARAM_PROFILE` + `PARAM_TYPE` + `PARAM_AUTH` + the credit amount + `cart.itemName1` + `cart.itemPrice1` + `randomizer` + the shop's password, empty values left out.
- **The lines** come from the Sales Order at the prices the customer pays (with VAT), so they add up to its `grand_total` (any rounding put on the last line). Shipping and other charges go as a line named "Przesyłka"; discounts as lowered prices. The bank refuses a line at 0.00, so a free line (a gift, a 100% coupon) is left out.
- **Credit Agricole Application** (a doctype, one per Sales Order, made with the link): `sales_order`, `order_id` (what was sent as `cart.orderNumber`), `token` (random, unguessable, `secrets.token_urlsafe`), `amount`, `link`, `sent_on`, and later what phase 3 learns (`application_no`, the bank's status). The **order id** is the Sales Order's name, not the WooCommerce id: it is ERPNext's, and stays when the shop changes. With 1b built, Credit Agricole Settings' `order_id_source` is set to Credit Agricole Application, and phase 3 asks the bank by whatever `order_id` holds, so the choice can change without touching the checks.
- The page refuses a token whose Sales Order is cancelled, closed or paid, and tells the customer so. It shows the order's total and lines before sending them on.
- **Emailing** (as above) uses an Email Template of Credit Agricole Settings, with the link. The link is also on the Sales Order (a button that copies it), so staff can send it another way.
- **Credit Agricole Settings** (made in phase 3) gets what the links need: `offer_id` (the 0% offer), `public_url` (the address the links start with, which customers' browsers reach) and `email_template`. Everything the bank gave or agreed is set there, nothing in code or site config.
- **Where the page lives.** Only this page needs to be reachable from the internet: the customer's browser opens it, and the bank checks that the application comes from a **source URL** registered with it (the address of the page that posts the form), refusing others. The status checks of phase 3 are calls ERPNext makes out to the bank, which need no public address, and the bank's push notifications aren't used. So ERPNext needn't be public as a whole: a reverse proxy or tunnel can publish this one path of it under a public host name, and that host is what the bank registers and `public_url` holds. If ERPNext ends up public anyway, its own address does. Until one of these is decided, the links can be made but not opened by customers.
- **Return:** the bank sends the customer back, accepted or refused, to the shop's main page (`https://kosiarkiluba.pl/`), which is agreed with the bank, not sent by the app. The bank's page asks for return pages that show its own text (accepted: the agreement is on its way; refused: contact the shop and choose another way to pay), which the main page doesn't: confirm with the bank that it accepts that.

Start at: Credit Agricole's "Instrukcja integracji dla sklepów internetowych" (sections on the POST form, the hash and the return URLs), Frappe's `www/` pages (`get_context`, `no_cache`).

## Phase 2: proforma transfers from PKO's MT940 statements

**Why:** The PKO statement is the only proof of a bank transfer. Today a person reads it and marks the orders paid. Transfers carry the proforma's number and the exact amount, which is enough to book them.

Only **proforma transfers** are taken from a statement: deposits whose title names a proforma. Everything else on it (Przelewy24's and Credit Agricole's payouts, supplier refunds, outgoing payments) is left out, for people and ERPNext's own tools. So is a customer's transfer whose title names no proforma, such as one titled with the order number (as customers do today, before the proformas: `ZAMÓWIENI NR 8761` in the sample): the proforma asks strictly for its number, and a transfer without it is booked by hand. Never match order numbers, names or amounts instead.

- **PKO Statement Import** (a doctype, one per uploaded file): the company's PKO Bank Account, the attached file, and its counts (proforma transfers booked, already registered, waiting for a person; other operations left out) and log. Start Import runs a job, and can be run again: it books only what is missing.
- **Reading the file:** decoded as **ISO-8859-2** (CP1250 differs only in a few Polish letters, never in the digits, letters and separators of a proforma's number, so either would do) and parsed with the `mt940` library (an ERPNext dependency, 5.1.3 on the bench), which reads PKO's files as they are (checked on two real statements of December 2026, with a customer's transfer, outgoing transfers and a card payment, and against PKO's published structure, see Start at): the balances, and for each operation the amount with its sign (deposits are `C`), the value and entry dates, `bank_reference` and the whole `:86:` in `transaction_details`. `:25:` is `/PL` and the account's 26 digits, and must be the Bank Account's. `:61:`'s second line is the operation code, a space and `0` for a booked operation or `1` for one off the books (`pozaksięgowa`): only booked ones are taken. The app splits `transaction_details` into its subfields (`~NN`, one a line, always all present): the operation code (`020~00` and three characters, also after `N` in `:61:`: `T53` a transfer in, `152` a transfer out, `114` a card payment), the title (`~20`–`~25`, joined as they are: a line is continued by the next only when it is a full 27 characters, spaces included), the other party's name and address (`~32`–`~33`, one text cut at 27 characters, so joined and kept whole: the name can't be told from the address), its bank's sort code (`~30`, or a SWIFT code for card payments), account (`~31`, digits 11–26 of its NRB) and IBAN (`~38`). A split payment's title is tagged (`/VAT/…/IDC/…/INV/…/TXT/…`), and the proforma's number is looked for in the whole of it. An empty subfield is `˙` (byte 255), which the library keeps: the app treats it as empty. ERPNext's Bank Statement Import can't do this: it decodes the file as UTF-8 and keeps the whole `:86:` as the description.
- **The transaction id** of each operation is the 16 characters after `//` in `:61:`, PKO's operation number and group number (8 each; `8440501000164604` for the customer's transfer in the sample), the library's `bank_reference`. It is in the file only: iPKO and the PDF statements don't show it, so PKO's structure is taken at its word. Before the `//` is `NONREF`, or a reference of the payer's own (up to 16 characters), which is not the id. It is the only thing that tells operations apart: the sample has two outgoing transfers of the same day, amount, title and payee, with different numbers. A daily file holds the operations booked that day, a monthly one those of the month, so the two overlap, which the registry and the Bank Transactions' ids make harmless.
- **The proforma's number** is found in the title as people type it: in any case, with spaces, slashes or nothing between its parts, and without the counter's zeros (`PRO-2026-00012`, `pro 2026 12`, `PRO/2026/12`), by a pattern built from the naming series rather than by exact text.
- **For each proforma transfer**, in order:
  1. Its transaction id is registered (a Payment Entry that isn't cancelled carries it): nothing is booked. Its Bank Transaction is made if missing and reconciled with that Payment Entry.
  2. **Booked by hand already:** the proforma's Sales Order has a submitted Payment Entry received on the PKO Bank Account's account, for the deposit's amount, that no Bank Transaction is reconciled with yet: nothing is booked: the transfer's Bank Transaction is reconciled with that Payment Entry, and the transaction id is written into its `reference_no`, so it is in order and in the registry like any other (step 1 finds it from then on). ERPNext doesn't let `reference_no` change after submit, but it books nothing, so it is written with `frappe.db.set_value`, and a comment on the Payment Entry says what it held before and which statement set it. Never make the field editable after submit for everyone (a Property Setter) to do this.
  3. Its proforma's Sales Order still owes something (submitted, not Closed or Completed, `advance_paid` below its total, paid by nothing but earlier proforma transfers of its own): **booked**. A Payment Entry from the Customer, an advance on the Sales Order (`get_payment_entry("Sales Order", …)`), received on the PKO Bank Account's account, for the whole deposit, dated the bank's date, `reference_no` the transaction id, `mode_of_payment` the map's; submitted. A deposit below what is owed books part of it, and the Sales Order stays partly paid until a later proforma transfer completes it. A deposit above it is booked whole: the order's part allocated to it, the rest an unallocated advance of the Customer's, for a person to refund (decided). A transfer that reaches or passes what is owed makes the order's invoice (Invoices once an order is paid in full). This widens `book_advance_payment`, which refuses more than is owed, and `get_unpayable_reason`, which refuses any order with a payment, for proforma transfers only.
  4. Otherwise (a Sales Order paid already, or paid in part some other way, cancelled or closed, a number that names no proforma): **waits for a person**, with the reason, on the import's log and the Bank Transaction.
  - A submitted **Bank Transaction** holds each proforma transfer (title in `description`, the payer in `bank_party_name`, `bank_party_iban`, `bank_party_account_number`, the transaction id in `transaction_id`), reconciled with its Payment Entry (ERPNext's `reconcile_vouchers`). Bank Transaction's `transaction_id` isn't unique in ERPNext, so the import checks it itself.
- All under conduit's lock of the order (Frappe's `filelock` with the name `SynchroniseSalesOrder.get_lock_name` gives), so a pull that cancels or amends the Sales Order doesn't race the booking.

Start at: PKO's "Struktura pliku wyjściowego - Raport MT940" (`https://www.pkobp.pl/api/public/4e304fef-df9c-491f-83d5-6569c259fde5.pdf`, 6 pages, with an example file), `erpnext/accounts/doctype/bank_statement_import/bank_statement_import.py` (`convert_mt940_to_csv`, `get_transaction_reference`), `erpnext/accounts/doctype/bank_transaction/`, `erpnext/accounts/doctype/bank_reconciliation_tool/bank_reconciliation_tool.py` (`reconcile_vouchers`), the `mt940` package in the bench's env, conduit's `tasks/order_import.py` (`make_payment_entry`).

## Phase 3: Przelewy24 and Credit Agricole

**Why:** Two thirds of the orders between them. Today a person opens each panel to see whether an order is paid. Doesn't depend on phase 2 or 1b: Credit Agricole is asked by the WooCommerce id, which the shop's native integration sends and staff type today.

**Przelewy24 is built** (CLAUDE.md, Processors): Przelewy24 Settings, the client, the Payment Confirmation, `tasks/check_payments.py`, the hourly job and the Check Payments button of Przelewy24 Settings, booking an advance under conduit's lock. It is disabled until its credentials are entered.

### Przelewy24: what to settle against the real API

The code was written without having read a real answer of `transaction/by/sessionId`, so it books only what it is sure of and sends the rest to Needs Review. The first real answer (8681, paid, 2026-12-13) settled the date: `date` and `dateOfTransaction` are digits, `YYYYMMDDHHMM` (`202611302227`), in Poland's time (the minute WooCommerce shows the order paid, 22:27:59), which `parse_transaction_date` now reads. That answer also gave a non-zero `orderId` equal to the plugin's `_p24_order_id`, the `sessionId` exactly as asked, `currency`, `amount` in grosze, `fee` (a string, in grosze), `batchId` and `paymentMethod`, besides the customer's data, which isn't kept. Settle these once the credentials are in (Przelewy24 Settings: POS ID, report key, and tick **Log All Requests**, so every answer is kept as an Integration Request of service Przelewy24; untick it once settled). Ask with **Check Payments** on Przelewy24 Settings, giving it one Sales Order, a paid one first (on the dev site: 8681, `SAL-ORD-2026-00009`), then read its Integration Request's output and its Payment Confirmation's "What the Processor Said". Integration Requests are written with `frappe.deferred_insert`, which Frappe saves every 15 minutes (`frappe.deferred_insert.save_to_db`): an answer shows up in the list only after that.

- **Whether `amount` always equals the order's total.** It is compared with the WooCommerce order's `total` in grosze, and an amount that differs is Needs Review ("Przelewy24's amount … isn't the order's total …"), as is one the Sales Order doesn't owe. 8681's was (601600 for 6016.00). Check: `amount` against `total` for the other paid orders, 8679, 8557 and 8535, (and any surcharge or fee setting of the plugin: Przelewy24's commission is in `fee`, not in `amount`, if the API says what its spec says). If the plugin adds a surcharge the customer pays, decide whether the Payment Entry takes Przelewy24's amount (and how the difference is booked) before relaxing the comparison.
- **What happens to `_p24_order_session_id` when a customer pays again after a failed payment.** The check asks by the one session id the order's meta has. If the plugin registers a new transaction (a new `sessionId`) on a retry and overwrites the meta, the check sees the newest; if it keeps the first, a paid retry looks unpaid (status 0, Waiting) forever. Check: find an order of the shop that had a failed payment and a retry (its order notes in WooCommerce show the Przelewy24 attempts), compare its meta's session id and `_p24_order_id` with the transactions the Przelewy24 panel lists for it. On the dev site, 8763 (`SAL-ORD-2026-00007`, `on-hold`) is the one to look at: it is still on hold yet has a `_p24_order_id` (`4877522822`). Its answer also shows what an unpaid or abandoned transaction says (status, `orderId`, `dateOfTransaction`).
- **Also worth a look in the first answers:** whether `orderId` is given (non-zero) before the payment; and what a 404 looks like for a session Przelewy24 doesn't know (it is Needs Review, "doesn't know the transaction").

Until these are settled, leave the hourly job to find Needs Review orders rather than relaxing the checks. Each Needs Review confirmation says why.

### Przelewy24: the sandbox's secrets for the live tests (for the user)

The live tests (`polish_payments/tests/live/test_przelewy24_sandbox.py`) skip until they have a Przelewy24 sandbox account's credentials: the app itself always asks production, and only these tests ask the sandbox.

**Why:** they are what tells that Przelewy24 changed its API, or that the client no longer reads it as it answers (a transaction read back, the credentials check, the signature with the CRC key), before the hourly job finds out on real orders.

**To do:** ask Przelewy24 for a sandbox account if the shop has none (it is separate from production, with its own panel at `sandbox.przelewy24.pl`), then put its `P24_SANDBOX_MERCHANT_ID`, `P24_SANDBOX_REPORT_KEY` (the sandbox panel's "Klucz do raportów"), `P24_SANDBOX_CRC` and, if it differs from the merchant ID, `P24_SANDBOX_POS_ID` in `development/live-tests.env` (`NAME=value` lines) and, as secrets, in this repo's GitHub Environment `live` (Settings, Environments). Then run them as development/CLAUDE.md's "Live tests" says, with `--app polish_payments`, and from Actions (Live tests, Run workflow). They were checked only against a stand-in for the sandbox so far: their first real run may show how the sandbox really answers a transaction registered and not paid, or one it doesn't know.

### Credit Agricole (parked)

Credit Agricole's half is parked until the shop's native Credit Agricole integration is finished and has been looked at (see Open questions). The framework is built for it to be added as a second processor:

1. **The processor:** a `credit_agricole/` package with a client and a `check(sales_order, wc_order)`, and its entry in `processors.PROCESSORS` (settings doctype Credit Agricole Settings, default Mode of Payment and account name "Credit Agricole Raty", its gateway id once the native integration has one). The app then makes the Mode of Payment, its clearing account in each shop company and the settings' preset, as for Przelewy24. Add "Credit Agricole" to the Payment Confirmation's `processor` options and the workspace's Providers card, sidebar and Integration Requests filter (`test_desk.py` checks the card against `PROCESSORS`).
2. **Credit Agricole Settings:** enabled, `pos_id` (`PSP` and 7 digits), `password` (Password: the one agreed with the bank, 8–64 characters; it signs `readCreditDetails`), `mode_of_payment`, and `order_id_source` (Select: what the bank knows each order by, as sent in `cart.orderNumber`): **WooCommerce ID** (default: the shop's native integration, and the links staff make by hand), WooCommerce Order Number (`po_no`, in case the plugin sends the number), or Credit Agricole Application (phase 1b, if built). Phase 1b adds its own fields.
3. **The client:** `GET https://ewniosek.credit-agricole.pl/eWniosek/comm/getApplicationsStatus?posId=…&orderId=…&resp=json`, with the order's **bank order id**, given by one function (`get_bank_order_id(sales_order)`) from `order_id_source`: its `woocommerce_id` by default, its `po_no`, or the `order_id` of its Credit Agricole Application (a Sales Order without one isn't asked about). Orders from before the system starts aren't asked either way: they come in through conduit's WooCommerce Order Import, which books their payment itself. It answers `applicationFound`, `exchangeStatusCode` and `statusDescription`. **S60** (the agreement signed and approved, the goods may be shipped) is paid; S90 (refused, or withdrawn) is refused; E01 (cancelled: the customer has another application running) is refused; the rest (S30, S50, S55, S56, S57, S70, none yet, and no application found: the customer may not have finished the form) is waiting. On S60, `POST https://ewniosek.credit-agricole.pl/eWniosek/rest/readCreditDetails` with `partnerID`, `applNumberExt` (the same bank order id) and `paramHash` (MD5 of `partnerID` + `applNumberExt` + password) gives `applNumberCA` (the contract number, the `external_id`), `creditAmount` (the amount) and `assetPriceSum` (must be the order's total). Retried and logged as Przelewy24's client is, as service "Credit Agricole".
4. **What the shared part already does for it:** Refused (S90, E01) books nothing and comments on the Sales Order once; a Paid without a date is dated when the check first saw it paid; amount and currency are checked against what the Sales Order still owes. Still to add: a Credit Agricole order the bank doesn't know by the end of `lookback_days` is Needs Review (today Waiting orders simply age out of the check), and `creditAmount` below the total (a `downpayment` the customer pays the shop directly) books the credit only, the rest staying to pay by transfer, which `book` refuses today as it wants the whole amount owed.

Start at: Credit Agricole's "Instrukcja integracji dla sklepów internetowych" (`https://www.credit-agricole.pl/klienci-indywidualni/kredyty/instrukcja-integracji-dla-sklepow-internetowych`, sections on `getApplicationsStatus`, the status codes and `readCreditDetails`); `przelewy24/` as the model; `tasks/check_payments.py` (`book`).

## Invoices once an order is paid in full, and their fiscal receipts (planned)

Decided by the user. This app makes the shop's Sales Invoices, and prints a consumer's fiscal receipt before its invoice is submitted, through a connector app: [posnet_connector](https://github.com/MrPondi/posnet_connector) (on this bench, `../posnet_connector`), for the shop's Posnet Temo Online. ksef_bridge then sends every submitted invoice to KSeF and emails it to the customer (its phase 4), with no check of the receipt: a consumer's invoice is submitted only once its receipt is printed.

Every sale to a buyer without a NIP is registered on the fiscal printer (a receipt) before its invoice exists in law. A consumer invoice is never issued without a receipt before it. This was planned in ksef_bridge's phase 4 at first, and moved here, as this app makes the invoices. Not built until tested at length and agreed with the accountant.

### Making the invoice

- **When** (decided): once a booking of this app's leaves the Sales Order paid in full, the app makes its Sales Invoice, which takes the advances. Never before: an order paid in part gets no invoice yet.
  - **Przelewy24:** always, as its check books only the whole order.
  - **Bank transfer:** when the proforma transfer, with what the order had before, reaches or passes its total (phase 2: a transfer above the total is booked whole, the surplus an unallocated advance of the Customer's for a person to refund; one below it is booked, and the order is invoiced by the transfer that completes it).
  - **Credit Agricole:** on the accepted application (S60), whose credit pays the order.
  - Made by a job after the booking's commit (the Sales Order's name, `long`, `job_id` + `deduplicate`), under the order's lock, so an invoice that fails never undoes the payment: it is logged, and a person makes it from the Sales Order. The job makes none when the order is owed anything, or has an invoice already (conduit's `get_order_invoices`, drafts included).
- **Its advances.** The invoice is made with ERPNext's `make_sales_invoice` and `allocate_advances_automatically` ticked, so it takes the Payment Entries of the order (`_set_advances`). The app also makes it the default of every new Sales Invoice (Site setup, below), so one a person makes from the Sales Order takes them too: on a fresh site it is off, and ERPNext's mapper then takes no advance.
- **Company or person: the NIP on the WooCommerce order** (decided). conduit gives the order's Customer the NIP of the order when it creates the Sales Order, and ERPNext fetches the Customer's `tax_id` onto the Sales Order and onto the invoice (on every save: the field is read-only and fetched, so the app never writes it). The invoice's `tax_id` is what every later step tests. In Polish law an invoice without the buyer's NIP is not a company's, so one made by hand without it is a consumer's.
- **A regular VAT invoice** (decided), not an advance invoice: the order is paid in full when it is made.
- **Its lines are the receipt's.** Shipping is on lines of the order (decided; conduit books it as a charge today, see Changes asked of woocommerce_conduit): taxed at the goods' rates by their share of the order, as conduit splits it now, with one shipping line per VAT rate, so the invoice shows how it is taxed, its items add up to its total, and the receipt is its items.
  - **With a NIP**, the invoice is submitted at once.
  - **Without**, while the switch is on, it is kept as a draft, for staff to submit when the fiscal printer is on: submitting prints its receipt (Fiscal receipts, below). With the switch off, it is submitted at once.
- **Dated when submitted** (decided): every Sales Invoice of the site, this app's or a person's, whatever the switch, takes the date and time it is submitted, not the payment's; a consumer's takes its receipt's. Invoices haven't been backdated since KSeF started. The one exception is conduit's WooCommerce Order Import (`frappe.flags.woocommerce_order_import`), which dates the old orders it imports when they were paid: those are for lookup only.
- **conduit's Order Import** makes and submits an invoice at payment today (`make_invoice`), a consumer's with no receipt. It must not invoice once the switch is on (Changes asked of woocommerce_conduit).

### Site setup

The settings a shop's invoices need are the app's to make (decided), on install and after every migrate, as it makes its Modes of Payment (`install.set_up`). Today they are manual steps of development/CLAUDE.md's "Setting up a new site", which then points here.

- **Disable Rounded Total**, in Global Defaults, so a document keeps its grosze and the payments match its total (what `describe_rounding` warns of today).
- **VAT included in the rates.** On the Sales Taxes and Charges Template of each WooCommerce Server (`sales_taxes_and_charges_template`), "Is this Tax included in Basic Rate?" (`included_in_print_rate`) ticked on its VAT rows (`get_vat_rows`, conduit's `tasks/taxes.py`, which reads the first of them as `prices_include_tax`), as the shop's prices are gross.
- **Advances taken by every new Sales Invoice:** `allocate_advances_automatically` ticked by default (a Property Setter), so an invoice made from a paid Sales Order, by the app or a person, takes its Payment Entries.

The tests' fixtures keep ticking `disable_rounded_total` on their own Sales Orders, as a test can't count on the site's.

### The switch

"Consumer invoices as drafts, printed on submit" (decided), one checkbox in Polish Payments Settings for the whole site, not one per Company (decided). It is off until the old finance program is retired: ERPNext's invoices are then for the books only, and customers get the old program's.

- **Off:** every invoice is submitted at once, a consumer's too, and nothing prints.
- **Off is off.** No cut-over date: it applies to the payments completed while it is on, and never goes back to invoices made before.
- **The order with ksef_bridge's "Send to KSeF"** (on its KSeF Connection, per Company): this one goes on first and off last, so a consumer invoice is never sent to KSeF without its receipt.

  | This switch | ksef_bridge's | What happens |
  |---|---|---|
  | off | off | Every invoice submitted at once; nothing printed or sent (the old program issues them). |
  | on | off | Consumer invoices wait as drafts; staff submit them, and they print. Nothing goes to KSeF. |
  | on | on | The whole flow. |
  | off | on | Not allowed: consumer invoices would be submitted without a receipt, then sent. |

  This one refuses to be turned off while ksef_bridge's is on for any company, and ksef_bridge's refuses to be turned on for a company while this one is off. Each checks the other softly, when it is installed: neither app depends on the other.
- **A payment never reaches the printer.** While the switch is on, the app's own jobs never submit a consumer invoice: only staff's Submit prints. So a printer that is off makes no errors pile up through the day.

### Fiscal receipts

- **Which invoices.** While the switch is on, every Sales Invoice without the buyer's NIP is printed when it is submitted, one made by hand included: no exceptions. A return or correction (`is_return`, a refund to zero included) never goes through the printer.
- **Commercial invoices are untouched.** An invoice with the buyer's NIP is never printed, as a B2B sale is documented by its KSeF invoice. It is submitted with no fiscal step, check or wait.
- **Nothing prints on its own**, on save or on a schedule. A draft without a NIP has `fiscal_status` Pending until it is submitted.
- **Submitting prints.** Submitting a Pending invoice prints its receipt, and the invoice is submitted only if the receipt prints. Staff submit whenever they like, with the printer on:
  - **one invoice** with the form's Submit;
  - **many** with the list's Actions → Submit. Frappe submits fewer than 20 inside the request, and up to 500 in a background job (`short` queue, 1000 s timeout). Each invoice is committed on its own, and one that fails is rolled back alone while the rest carry on. Sales Invoice isn't `queue_in_background`, so `doc.submit()` runs this app's hooks directly.

  There is no button of this app's own for printing.
- **A bulk Submit stops at the printer** (decided). The loop goes through the invoices in order, each printed and submitted before the next.
  - The first that fails at the printer makes the rest of the run fail at once, without trying the printer again: they stay Pending drafts, for the next Submit once the printer is back. The printer is tried once per run, not once per invoice, so the run never waits out a connection timeout per invoice.
  - The invoices printed before it are submitted.
  - One that printed but whose submit rolled back is a Printed draft, locked (below). Submitted again, alone or in another batch, it is submitted without going to the printer.
  - **Every failure says which of three it is** (decided), and posnet_connector shows it as an error banner at the top of the invoice:
    1. **The invoice is invalid**, found by the connector's own checks before anything is sent (the lines don't add up to the total, a VAT rate without a slot, a Mode of Payment without a type). It concerns that invoice alone: the run carries on.
    2. **The printer failed**: Offline, Uncertain, or the printer's own error. It stops the rest of the run.
    3. **Not tried**, as an earlier invoice of the run failed at the printer (2). Nothing was sent.
- **The Sales Invoice is the only record** (decided): its fiscal state is on the invoice itself, in no other doctype, as the invoice may not properly exist without its receipt. The fields are custom fields in `custom_fields.py`, read-only and no-copy:
  - `fiscal_status`: Not Required (the buyer has a NIP, a return, or submitted with the switch off), Pending, Printed, Uncertain or Failed;
  - the receipt's number, the printer's unique number, when it was printed, and the last message, including the printer's error;
  - the last failure's category (invalid invoice, printer failed, not tried), which posnet_connector's banner shows;
  - the exchange with the printer at the last attempt, as the connector logged it (a long text field: the log is on the invoice too).
- **How Submit prints, exactly once.** The printing happens inside the submit's own transaction, so a rollback must not lose a receipt that was printed:
  - **Every invoice is dated when it is submitted** (decided): a `before_validate` hook that acts only for the submit (`doc._action == "submit"`) unticks `set_posting_time`, so ERPNext's own `validate_posting_time` (in its `validate`, which a `validate` hook would run after) dates it now, before the due dates and payment schedule are worked out from it; in `before_submit` they would already be set from the earlier date. An amendment is dated so too, though ERPNext ticks `set_posting_time` on one. A consumer invoice is dated when its receipt prints, as the receipt comes first: the Printed answer carries the receipt's date and time, and the invoice takes them (a receipt of another date throws, as The clock says). On a draft that is already Printed (below), it takes the receipt's date, time and number instead, and nothing prints.
  - `on_submit` prints last, after ERPNext's own `on_submit` has made the GL and stock entries, so most failures happen before anything prints. Just before printing, it sets a marker in Redis (`frappe.cache`) that no DB rollback undoes.
  - **The receipt prints:** its fields are written on the invoice in the same transaction. A `frappe.db.after_rollback` callback (Frappe 16: it runs after a full rollback, in a fresh transaction) is queued with them. If anything after the print fails, the rollback undoes the submit, and the callback writes the same fields onto the draft and commits. The invoice is then a draft with `fiscal_status` Printed. The next Submit doesn't print it again, and its lines and totals can no longer change. Both the form's Submit and the bulk loop roll back in full, not to a savepoint, so the callback runs.
  - **The printer fails:** `on_submit` throws, and the submit rolls back. For Refused or Uncertain, the `after_rollback` callback writes the status, the failure's category and the reason onto the draft. For Offline, and for an invoice not tried, it writes only the category and the message: the invoice stays Pending.
  - **The process is killed** between the print and the commit (a gunicorn or job timeout, a crash): no callback runs. The Redis marker is what's left, and the next Submit finds "printing began, no receipt on the invoice". The invoice becomes Uncertain, never printed again on a guess.
  - The marker is cleared after the commit (`after_commit`). Redis outliving a few seconds is enough, as the marker only matters in that window.
- **The printer being off is normal**, an info and not an error: "The fiscal printer is offline: the invoice was not submitted."
  - The first Offline is remembered for a minute or two: that is how the rest of a bulk Submit fail at once (above).
  - Frappe's bulk loop writes its own "Bulk action failed" Error Log for each invoice that fails. That can't be turned off without patching Frappe, so a bulk Submit with the printer off leaves one Error Log per invoice.
- **One connection.** The printer takes one connection at a time, so every print takes one lock. A Submit that finds the printer busy waits a few seconds, then says so.
- **The clock.** Before printing, check that the printer's clock agrees with the server's, as the invoice takes the receipt's date. A submit that runs past midnight between the two dates throws, and the next Submit uses the receipt's date.
- **This app owns the rule and the state; a connector app talks to the printer.** posnet_connector (an app of its own, which depends on this one) implements the hook `fiscal_printer`. This app knows no printer. With no connector installed, a Pending invoice can't be submitted.
- **Where the printer is.** The old finance program does the printing today, through InsERT's Menedżer Urządzeń Zewnętrznych. ERPNext reaches the printer by IP, as it runs on the same network.
- **The hook** takes one invoice at a time, as plain data: the company (which says the printer), the lines (the invoice's items, shipping among them: name, quantity, gross unit price, gross amount, VAT rate %, discount), the payments (Mode of Payment, amount), and the total. It answers with one of four outcomes, each with the exchange's log (the invoice's log field):
  - **Printed**, with the receipt's number, its date and time, and the printer's unique number;
  - **Offline**: it couldn't connect, so nothing was sent;
  - **Refused**: nothing was printed, with the reason and its category: the connector's own check refused the invoice before sending (invalid invoice, no code), or the printer rejected the receipt and cancelled it (printer failed, its code and message);
  - **Uncertain**: the connection was lost after the receipt began, and its outcome couldn't be read back.
- **The receipt's payments are the invoice's advances** (decided). The shop's invoices aren't POS invoices and have no payments table: the money is on this app's Payment Entries, which the invoice takes as advances. Each allocated advance is a payment of the receipt, by its Payment Entry's Mode of Payment, which posnet_connector maps to the printer's payment type. So every Payment Entry the app books must carry the Mode of Payment the money came by.
- **The hook is agreed first.** posnet_connector is built against it, so it can start as soon as its data is settled. Its shape, agreed with the user (2026-12-13); posnet_connector's ROADMAP.md copies it, and both change together:

  ```python
  # posnet_connector's hooks.py; this app calls the last app's: frappe.get_hooks("fiscal_printer")[-1]
  fiscal_printer = "posnet_connector.receipt.print_receipt"

  def print_receipt(receipt: dict) -> dict: ...

  receipt = {
  	"invoice": "ACC-SINV-2027-00012",  # for the connector's lock and log only
  	"company": "Prestige Garden",  # says which printer
  	"currency": "PLN",  # any other: Refused, invalid invoice
  	"lines": [  # the invoice's items, shipping included (a line per VAT rate)
  		{"name": "Robot koszący …", "qty": 1.0, "rate": 6699.0, "amount": 6699.0, "discount": 0.0, "vat_rate": 23.0},
  	],
  	"payments": [{"mode_of_payment": "Przelewy24", "amount": 6699.0}],  # the allocated advances
  	"total": 6699.0,  # the invoice's grand total
  }
  answer = {
  	"outcome": "Printed",  # or "Offline", "Refused", "Uncertain"
  	"receipt_no": "…", "printed_at": datetime,  # Poland's time, naive; Printed only
  	"printer_id": "…",  # the printer's unique number; Printed only
  	"category": "invalid_invoice",  # or "printer_failed"; Refused only
  	"code": None, "message": "…",  # the printer's code and message, or the connector's reason
  	"log": "…",  # the exchange, kept on the invoice
  }
  ```

  Amounts are gross, in the invoice's currency, rounded to the grosz; `rate` × `qty` − `discount` is `amount`, and the lines' amounts add up to `total`, as do the payments'. An invoice with charges besides its VAT rows in its taxes table (one made before conduit puts shipping on lines) is Refused as invalid by this app, before the hook. The printer's clock disagreeing with the server's is Refused, printer failed; the printer busy (its lock held past the wait) is Offline.
- **A dropped connection is retried; an unreachable printer isn't.**
  - Before a receipt begins, a failed connection or an unanswered status query means Offline.
  - Once a receipt has begun, the connector reconnects a few times within a minute and reads the outcome from the printer.
  - Only if that fails is the invoice Uncertain. A person then settles it on the invoice (Mark as Printed with the receipt's number, or Back to Pending). It is never printed again on its own.
- **Totals and names:**
  - The receipt's gross total must equal the invoice's grand total to the grosz.
  - The printer computes VAT per rate over the whole receipt, so its VAT may differ from ERPNext's by a grosz.
  - Line names are the item's name, at most 40 characters, and stable: the printer refuses a name it sold before at another VAT rate.
- **Tests** use a fake connector, so this app's tests never need a printer. They cover each path: a failure after the print, with the `after_rollback` callback; a killed process, with the marker; Offline in a bulk Submit.

## Desk

The **Polish Payments** workspace is built (CLAUDE.md, Desk), named so as ERPNext has a Payments workspace already. Still to add, with their phases: a Number Card of the proforma transfers waiting for a person and a shortcut to the PKO Statement Imports (phase 2), and Credit Agricole Settings on the Providers card (Credit Agricole).

## Later

- **The processors' payouts and commissions.** Przelewy24 pays the shop's balance out to PKO on request or monthly (its batches: `GET /api/v1/report/history?type=batch`, `GET /api/v1/report/batch/details`, with the `fee` of each transaction); Credit Agricole pays the day after, one transfer for every customer accepted. Each payout would move its orders' money from the processor's clearing account to PKO, book what the processor kept, and be reconciled with the payout on the statement, which phase 2 leaves out today. Until then people book the payouts by hand (an Internal Transfer from the clearing account to PKO). Each Payment Confirmation already keeps its transaction's fee (Przelewy24's `fee`), and the workspace's Processor Fees card adds them up, so the commission of a payout can be checked against them, but nothing books them yet.
- **Advance invoice when paid** (faktura zaliczkowa). Polish VAT is due when an advance comes in (art. 19a ust. 8), so a payment booked before delivery may need a VAT invoice of the advance, and the final invoice then takes it. ERPNext has the parts (Advance Taxes and Charges on a Payment Entry, Company's `book_advance_payments_in_separate_party_account`), the accountant decides how. An order is invoiced once paid in full (Invoices once an order is paid in full), as a regular VAT invoice (decided), so this concerns only the payments that leave an order part-paid. Sending invoices to KSeF is `ksef_bridge`'s, not this app's (its phase 4).
- **Refunds:** Przelewy24's status 3, Credit Agricole's withdrawals after S60, and transfers back to customers are left to people. Booking them waits until they are frequent: the shop has made no WooCommerce refund since 2025 (conduit's ROADMAP).
- **Statements without a person:** PKO's API or a scheduled export instead of uploading files, once the import is trusted.
- **Credit Agricole's push:** the bank can call the shop when a status changes (`applicationStatusModified`, or a POST answered `OK`) instead of being asked hourly. Needs a public endpoint and the bank's configuration; hourly is enough for now.

## Changes asked of woocommerce_conduit

- **The gateway id on the Sales Order.** Conduit keeps the gateway's title in `woocommerce_payment_method`, and its id only when the title is too long. Titles are renamed, and two cheque titles name one gateway, so this app's map is keyed by id. A `woocommerce_payment_method_id` field (Data, read-only, no-copy, written on create and on every pull like the title) would let this app pick a gateway's Sales Orders from the database: the proforma on submit (phase 1a), the orders to check (phase 3), without reading the shop for it. Until it exists, the id is read from the WooCommerce order (`load_records` with `payment_method`). Conduit maps nothing itself: the map stays where it is used, here. Small, in conduit's `custom_fields.py` and `sync_sales_orders.py` (`get_payment_method`). With it, the map would also say which orders are this app's without reading the shop.
- **Shipping as a line of the order** (decided). conduit books shipping as Actual charges on the freight account, its VAT split across the goods' rates (`build_charges`, `split_vat_by_share`), or through a Shipping Rule. It should be on lines of the Sales Order instead: a shipping Item (a service, not stocked), taxed as now at the goods' rates by their share of the order (`get_vat_shares`), so one line per VAT rate, each with that rate's Item Tax Template, together what the shop charged. Then an invoice's items add up to its total, and its fiscal receipt and KSeF invoice show the shipping, and how it is taxed, as lines. Whether fees go the same way, and how the Shipping Method Map and its Shipping Rules fit, are conduit's to settle with the user.
- **No invoices from the Order Import while this app invoices.** conduit's WooCommerce Order Import makes and submits an order's invoice at payment (`make_invoice`), which would skip a consumer's receipt. Once a company's invoicing switch is on (Invoices once an order is paid in full), it must not invoice: either its sync is turned off, or it refuses to invoice while the switch is on (a soft check, as conduit doesn't depend on this app).

## Open questions

- **The dev site's `host_name`.** PDFs can't be made on the dev site (phase 1a). Setting `host_name` to `http://127.0.0.1:8000` (`bench --site development.localhost set-config host_name http://127.0.0.1:8000`, then restart bench) would let wkhtmltopdf reach the print CSS, but Frappe and woocommerce_conduit build outward links from it (emails, and any webhook URL conduit gives the shop). Set it, or add `development.localhost` to the container's hosts, or leave PDFs to production?
- **The shop's native Credit Agricole integration** (coming; Credit Agricole is parked until it is finished, and picked up in a thread of its own). Which plugin is it? What does it send as `cart.orderNumber`: the WooCommerce id, as expected, or the order number (sets `order_id_source`'s default)? Does it keep the bank's application number or status in the order's meta (phase 3 could read them through conduit, as it reads Przelewy24's)? What is its gateway id (it gets the Credit Agricole Raty Mode of Payment in the Payment Method Map; the renamed `cheque` stays mapped while its orders are open)? A status the plugin sets on the order is never booked on: the bank's API is.
- **Phase 1b's questions,** only if the native integration doesn't come:
  - **Credit Agricole's partner API.** Does the bank offer an API to create a "platforma kredytowa" application from an order (items, amount, customer's email, order id) and answer its `applicationId` link, as the panel does? Does `getApplicationsStatus` find such an application by the order id given? If yes, phase 1b uses it, and nothing of ERPNext has to be public. Ask the bank's account manager.
  - **Publishing the link page** (only without that API): ERPNext public as a whole, or only the link page's path through a reverse proxy or tunnel (phase 1b, Where the page lives)? Either way, its public host name is what the bank registers as a source URL.
- **Fiscal receipts, for the accountant:**
  - How soon after a sale (its payment) must the receipt be printed, when the printer is turned on only now and then? The daily report is due for each day with sales.
  - Returns never go through the printer (decided): where is the register of returns kept, which lowers the printer's turnover?
## Not planned

- **KSeF.** The invoices received in KSeF, and later sending the company's own, are `ksef_bridge`'s, an app of its own beside this one: purchase invoices, not the shop's payments, and it needs ERPNext alone.
- **Furgonetka Koszyk.** Its gateways leave the shop once ERPNext runs its back office.
- **Charging customers** (registering transactions, payment links, ERPNext Payment Requests). The shop's own plugins and its staff do that. This app only finds out what was paid.
- **Finding processor payments on the bank statement.** Their APIs are trusted; their payouts are a separate matter (see Later).
