### Polish Payments

Finds out which Sales Orders have been paid, by asking the Polish payment processors, records their Payment Entries in ERPNext, and makes their Sales Invoices.

The Sales Orders are those of WooCommerce orders, which [woocommerce_conduit](https://github.com/MrPondi/woocommerce_conduit) brings into ERPNext. The shop's own plugins and staff charge the customers; this app only finds out what was paid, and books it.

> **Status:** Przelewy24, the invoices of the orders it pays, and proformas for bank transfer orders are built. The PKO statements, Credit Agricole and fiscal receipts, described below as they are meant to work, are still to come: [ROADMAP.md](ROADMAP.md) is the plan.

### What it does

Each payment method of the shop is mapped to how its payments are confirmed:

| Payment method | The customer gets | Confirmed by | Booked as |
| --- | --- | --- | --- |
| **Bank transfer**, cash on delivery | A **Proforma Invoice** by email, with the PKO account number; the customer writes its number in the transfer's title | The transfer on the PKO statement, uploaded as an **MT940** file | A Payment Entry from the customer into PKO, reconciled with the statement's Bank Transaction |
| **Przelewy24** | – | Przelewy24's API: the payment is done | A Payment Entry from the customer into a Przelewy24 clearing account |
| **Credit Agricole Raty 0%** | – (the customer fills in the bank's form at checkout, through the shop's Credit Agricole integration) | Credit Agricole's API: the loan agreement is signed and approved | A Payment Entry from the customer, for the financed amount, into a Credit Agricole clearing account |

The processors are checked every hour, and on demand from the **Check Payments** button of their settings, for every order or for one Sales Order. Their word is trusted: nothing waits for their money to reach the bank. Moving it from the clearing accounts to PKO, and the commissions they keep, come later.

From a bank statement, only **proforma transfers** are read: deposits whose title has a proforma's number, typed however the customer typed it. Everything else on the statement is left to people.

A Payment Entry is an advance against the Sales Order, dated when the money moved, with its transaction's id as the Reference No. Before booking, the app looks for a Payment Entry with that id, and books nothing if there is one. So a payment booked by hand with Przelewy24's or Credit Agricole's id is passed over. PKO shows its transaction ids only in the MT940 file, so a transfer you book by hand, say to close a month before the statement comes, is recognised by its proforma's Sales Order: a Payment Entry on the PKO account for the same amount, which the import reconciles with the statement instead of booking the transfer again, writing the transaction id into it (a comment on it keeps what its Reference No was before). Running an import again, or importing an overlapping statement, books only what is missing. A Sales Order already paid, by a person or by a WooCommerce Order Import, is never booked again either. A payment that doesn't add up (another amount, a returned transaction, an order without its processor's reference) isn't booked: it waits for a person.

The proforma is ERPNext 16's own Proforma Invoice, printed with this app's Polish print format ("Faktura proforma": the seller's NIP, the lines with their VAT, the PKO account number, and the proforma's number to write in the transfer's title). It is made by itself when a bank transfer order's Sales Order is submitted, once per order; make another from the Sales Order's own button. It asks for payment; it is not a VAT invoice. When an unpaid order's Sales Order is cancelled (in the shop, or by you), its proformas are cancelled with it; a paid order's are not, and its cancel is refused, saying so: settle the payment, and cancel the proforma by hand to cancel the order anyway. The workspace counts the bank transfers still unpaid a week after their proforma.

#### Financing

For the shop, a loan for the customer is a payment in full: the lender pays the whole price, and the customer owes the lender, not the shop. So it is booked like any other payment of the customer, against the same Sales Order, once Credit Agricole says the agreement is signed and approved. The customer applies at checkout, through the shop's own Credit Agricole integration, which gives the bank the WooCommerce order id; the app asks the bank by that id, so status and Payment Entry happen without staff. (If the shop doesn't get that integration, the app can make the application links itself instead; see the roadmap.) If the application is refused, the Sales Order gets a note: the customer has to pay another way. A down payment the customer pays the shop directly stays to pay, like any transfer.

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app erpnext --branch version-16
bench get-app https://github.com/MrPondi/woocommerce_conduit --branch version-16
bench get-app $URL_OF_THIS_REPO --branch version-16
bench install-app polish_payments
```

Then:

- The app makes its Modes of Payment (Przelewy24, Przelew bankowy) and, for the company of each WooCommerce Server, the Przelewy24 clearing account (an account of type Bank under Bank Accounts, "Przelewy24 - …"), set as that Mode of Payment's account. Polish Payments Settings and each provider's settings say which Mode of Payment is theirs, preset to those made; pick another if you like.
- In Polish Payments Settings' Payment Method Map, **Add Missing Payment Methods** reads the shop's payment methods through woocommerce_conduit; give each its Mode of Payment: bank transfer and cash on delivery Przelew bankowy, Przelewy24 Przelewy24. A payment method without one is left alone.
- The app ticks Enable Proforma Invoice in Selling Settings and sets Faktura proforma as the default proforma print format; pick the email template proformas go out with there. Turn proformas off with Make Proformas in Polish Payments Settings.
- Proformas are made but not emailed until you tick Email Customers in Polish Payments Settings. Tick it once the site has a working outgoing Email Account.
- Give the company its PKO Bank Account, as the company's default (the proforma prints its number; statements are imported into it), its NIP (Tax ID) and an Address (the proforma prints both), and, once built, upload statements as PKO Statement Imports. Amounts are printed the Polish way (`6 699,00 zł`): the app sets the number format and the PLN currency's, unless you chose another.
- Przelewy24 Settings (and Credit Agricole Settings, once built) are under Providers on the Polish Payments workspace.
- On the site that runs the shop, and only there, let the bench's apps call real services: `bench --site <site> set-config -p integrations_live 1`. Without it, as on a restored or copied site, Przelewy24 is never asked.
- Fill in Przelewy24 Settings: the POS id and the report key from the Przelewy24 panel of the shop's production account (the app always asks production), and tick Enabled; saving checks that Przelewy24 takes them. Its orders are then checked every hour; to check now, use **Check Payments** on Przelewy24 Settings, empty for every order or with one Sales Order to see what Przelewy24 says about it. What Przelewy24 said about each order is a Payment Confirmation; those that need a person are counted on the workspace, and so is what Przelewy24 kept of the payments booked (Processor Fees, from each transaction's fee).
- Once built, fill in Credit Agricole Settings: the shop's id with the bank (PSP…), the password agreed with it, and which id the bank knows orders by (the WooCommerce ID, as the shop's integration sends it). Map the shop's Credit Agricole payment method to its Mode of Payment, Credit Agricole Raty, in the Payment Method Map.

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/polish_payments
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier

### CI

This app can use GitHub Actions for CI. The following workflows are configured:

- CI: Installs this app and runs its tests on every pull request and every push to `version-16`.
- Live tests: runs the tests that reach Przelewy24's sandbox (`polish_payments/tests/live`), with the secrets of the GitHub Environment `live`; started by hand, and weekly when there are commits since its last run; never on a push or a pull request. The app itself always asks Przelewy24's production.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.

### License

gpl-3.0
