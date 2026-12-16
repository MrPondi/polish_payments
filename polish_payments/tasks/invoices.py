"""
The shop's Sales Invoices: made once a booking of the app's leaves a Sales Order paid in full, as a regular VAT
invoice that takes the order's advances.

A Sales Order's `on_change` queues the job, as ERPNext writes `advance_paid` with `db_set` when a Payment Entry
is submitted, and conduit writes the status so when the shop's order leaves `on-hold`. `on-hold` is a person's
stop, not a wait for the payment: an On Hold Sales Order isn't invoiced, even paid, and gets its invoice once a
person releases the shop's order and conduit lifts the hold. The job, under the order's lock, checks everything
again, and makes the invoice only for an order a Payment Confirmation booked.

Every invoice is made and submitted at once, in one transaction, and never left a draft: its number is final and
gapless. While Polish Payments Settings' switch "Print Fiscal Receipts Before Consumer Invoices" is on, a
consumer's order (no buyer's NIP) is invoiced only once its fiscal receipt has printed, which isn't built yet: the
job leaves it uninvoiced.

The invoice's buyer is the Sales Order's Customer, and its NIP the Customer's, so the job invoices only an order
whose Customer conduit doesn't doubt: none while a finance flag of conduit's (one that may make the invoice wrong)
waits for a person, and none whose Customer's NIP isn't the one the order was placed with.
"""

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe import _
from frappe.utils import cstr, flt
from woocommerce_conduit.tasks.order_customer import normalise_tax_id
from woocommerce_conduit.tasks.order_status import get_order_invoices
from woocommerce_conduit.tasks.sync import without_item_price_writes

try:
	from woocommerce_conduit.tasks.order_status import has_open_finance_issue
except ImportError:
	# An older conduit, whose flags have no kind: every open flag holds the invoice (has_open_sync_issue)
	has_open_finance_issue = None

from polish_payments.booking import get_amount_owed, is_imported, is_submitted, order_lock
from polish_payments.sales_invoice import is_consumer, print_receipts_before_invoices
from polish_payments.transactions import savepoint

# conduit's field of the NIP the shop's order was placed with, empty when it had none
ORDER_TAX_ID_FIELD = "woocommerce_tax_id"

# conduit's mark of a flag raised since a person last dealt with the flags that may make the invoice wrong
FINANCE_ISSUE_FIELD = "woocommerce_finance_issue"

# A Sales Order ERPNext doesn't invoice (On Hold, Closed), or that is invoiced and delivered (Completed)
UNINVOICEABLE_STATUSES = ("On Hold", "Closed", "Completed")


def enqueue_invoice(doc, method=None) -> None:
	"""
	Sales Order on_change: make its invoice after commit, when a shop's order looks paid in full and uninvoiced.
	Only what the document says is checked here, as it runs on every change; the job checks the rest. A
	WooCommerce Order Import invoices the orders it imports itself.
	"""
	if frappe.flags.woocommerce_order_import or not doc.get("woocommerce_server"):
		return
	if doc.docstatus != 1 or doc.status in UNINVOICEABLE_STATUSES or flt(doc.get("per_billed")) > 0:
		return
	if flt(get_amount_owed(doc), 2) > 0:
		return
	frappe.enqueue(
		"polish_payments.tasks.invoices.make_invoice",
		queue="long",
		job_id=f"polish_payments_invoice::{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		sales_order=doc.name,
	)


def make_invoice(sales_order: str) -> str | None:
	"""
	Background job: the Sales Invoice of a Sales Order a booking of the app's paid in full, made and submitted.
	Its name, or None when none was made. One that fails is rolled back, with whatever it queued for the commit
	(a Sales Invoice's on_submit may queue its sending), logged and commented on the Sales Order, for a person
	to make from it: it is tried again when the Sales Order changes, and by the daily sweep.
	"""
	# The job may outlive its Sales Order, or have been queued by an attempt that was rolled back since
	if not is_submitted("Sales Order", sales_order):
		return None
	invoice = None
	try:
		with order_lock(sales_order):
			with savepoint("polish_payments_invoice"):
				doc = frappe.get_doc("Sales Order", sales_order)
				reason, for_a_person = check_invoiceable(doc)
				# Every other reason is a state the order leaves by itself, or one conduit's flag shows
				if reason and for_a_person:
					comment_once(
						doc,
						_(
							"Polish Payments made no Sales Invoice, as {0}. Check who bought it, and make its invoice by hand."
						).format(reason),
					)
				if not reason:
					invoice = create_invoice(doc)
			# Before the lock is let go, so a pull waiting for it sees the invoice
			commit()
	except Exception as error:
		frappe.log_error(
			f"Polish Payments: the invoice of {sales_order} wasn't made",
			reference_doctype="Sales Order",
			reference_name=sales_order,
		)
		frappe.clear_messages()
		if frappe.db.exists("Sales Order", sales_order):
			comment_once(
				frappe.get_doc("Sales Order", sales_order),
				_(
					"Polish Payments couldn't make its Sales Invoice: {0}. Make it from the Sales Order."
				).format(frappe.utils.strip_html(cstr(error))),
			)
		return None
	return invoice.name if invoice else None


def commit():
	# The invoice is made for good, as the job is done with the order
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def get_uninvoiceable_reason(sales_order) -> str | None:
	"""
	Why the app makes no invoice of a Sales Order, if it doesn't (`check_invoiceable`)
	"""
	return check_invoiceable(sales_order)[0]


def check_invoiceable(sales_order) -> tuple[str | None, bool]:
	"""
	Why the app makes no invoice of a Sales Order, if it doesn't, and whether that is for a person to settle:
	one not submitted, On Hold, Closed or Completed, one that still owes anything, one invoiced already (a draft
	included), one a WooCommerce Order Import made (whenever: `booking.is_imported`), one no booking of the
	app's paid, one whose payment the processor says was refunded, one conduit flagged with a finance issue no
	person has marked dealt with (has_open_sync_issue), one whose Customer's NIP isn't the order's (for a
	person), or a consumer's while the switch is on, which waits for its fiscal receipt
	"""
	if sales_order.docstatus != 1:
		return _("it isn't submitted"), False
	if sales_order.status in UNINVOICEABLE_STATUSES:
		return _("it is {0}").format(_(sales_order.status)), False
	if flt(get_amount_owed(sales_order), 2) > 0:
		return _("it isn't paid in full"), False
	if invoices := get_order_invoices(sales_order.name):
		return _("it is invoiced already: {0}").format(", ".join(row.name for row in invoices)), False
	# The old program invoiced it, and a person finishes by hand what the import left
	if is_imported(sales_order.name):
		return _("a WooCommerce Order Import made it"), False
	if not is_paid_by_app(sales_order.name):
		return _("no payment of Polish Payments' pays it"), False
	# A payment the processor says it gave back is a person's to settle, until they mark it dealt with
	if confirmation := get_refunded_confirmation(sales_order.name):
		return _("its processor says the payment was refunded ({0})").format(confirmation), False
	# A finance flag may say the Customer isn't the buyer ("check who bought it before invoicing"), or the totals
	# the shop's. Marking it dealt with writes the Sales Order (db_set), whose on_change queues the job again.
	if has_open_sync_issue(sales_order):
		return _(
			"it has a WooCommerce sync issue that may make its invoice wrong, not yet marked dealt with"
		), False
	if reason := get_buyer_mismatch(sales_order):
		return reason, True
	# The invoice takes the Customer's NIP, as ERPNext fetches it on save
	if waits_for_receipt(sales_order):
		return _("its buyer has no NIP, so it is invoiced once its fiscal receipt has printed"), False
	return None, False


def has_open_sync_issue(sales_order) -> bool:
	"""
	Whether a flag of conduit's that may make the Sales Order's invoice wrong (its buyer, tax ID, lines, prices,
	VAT or totals, or the order cancelled, reopened or refunded in the shop) waits for a person: conduit's
	`has_open_finance_issue`. A flag that doesn't touch the invoice (a phone number the courier can't be given,
	an Item without a price) doesn't hold it. With a conduit that doesn't tell the kinds apart yet (no function,
	or its field not made by a migrate yet), every flag not marked dealt with holds the invoice, as before.
	"""
	if not conduit_tells_flags_apart():
		return bool(
			sales_order.get("woocommerce_sync_issue")
			and not sales_order.get("woocommerce_sync_issue_checked_on")
		)
	return has_open_finance_issue(sales_order)


def conduit_tells_flags_apart() -> bool:
	"""
	Whether the site's conduit marks the flags that may make the invoice wrong: its function, and its field
	made by a migrate. Without either, a finance flag would read as none, and the invoice would go past it.
	"""
	return has_open_finance_issue is not None and frappe.get_meta("Sales Order").has_field(
		FINANCE_ISSUE_FIELD
	)


def waits_for_receipt(sales_order) -> bool:
	"""
	Whether a consumer's order waits for its fiscal receipt before its invoice: while the switch is on, by the
	Customer's NIP, which the invoice takes
	"""
	return print_receipts_before_invoices() and is_consumer(
		frappe.db.get_value("Customer", sales_order.customer, "tax_id")
	)


def get_refunded_confirmation(sales_order: str) -> str | None:
	"""
	The Payment Confirmation of the Sales Order whose processor says its payment was refunded (the daily
	sweep's flag, alone or with Total Rose), if any, while no person has marked the refund dealt with: then the
	usual rules apply again
	"""
	from polish_payments.tasks.sweep import REFUND_ISSUES

	return frappe.db.get_value(
		"Payment Confirmation",
		{"sales_order": sales_order, "issue": ["in", REFUND_ISSUES], "refund_checked_on": ["is", "not set"]},
	)


def get_order_tax_id(sales_order) -> str | None:
	"""
	The NIP the shop's order of a Sales Order was placed with, as conduit keeps it ("" when it had none), or
	None when conduit keeps none: an older conduit, or a Sales Order not of a shop
	"""
	if not sales_order.get("woocommerce_server") or not frappe.get_meta("Sales Order").has_field(
		ORDER_TAX_ID_FIELD
	):
		return None
	return cstr(sales_order.get(ORDER_TAX_ID_FIELD)).strip()


def get_buyer_mismatch(sales_order) -> str | None:
	"""
	Why the Sales Order's Customer may not be the buyer the invoice must name: when the NIP its order was placed
	with isn't its Customer's, compared as conduit compares them (`PL 526-025-09-95` is `5260250995`). Either
	way round: a private order on a company's Customer would be invoiced to the company, and a company's order
	on a Customer without a NIP to a consumer. A Sales Order conduit couldn't read the NIP of (its patch left
	some older ones empty) waits for a person too, rather than be invoiced to a company it may not be.
	"""
	ordered = get_order_tax_id(sales_order)
	if ordered is None:
		return None
	customer = cstr(frappe.db.get_value("Customer", sales_order.customer, "tax_id")).strip()
	if normalise_tax_id(ordered) == normalise_tax_id(customer):
		return None
	return _("its order was placed with NIP {0}, but its Customer {1} has {2}").format(
		ordered or _("none"), sales_order.customer, customer or _("none")
	)


def comment_once(sales_order, content: str) -> None:
	"""
	A comment for a person on the Sales Order, unless it has it already: the job runs on every change of it
	"""
	if not frappe.db.exists(
		"Comment",
		{
			"reference_doctype": "Sales Order",
			"reference_name": sales_order.name,
			"comment_type": "Comment",
			"content": content,
		},
	):
		sales_order.add_comment("Comment", content)


def is_paid_by_app(sales_order: str) -> bool:
	"""
	Whether a booking of the app's pays the Sales Order: a processor's Payment Confirmation that booked a
	Payment Entry still submitted
	"""
	from polish_payments.tasks.check_payments import BOOKED

	payment_entries = frappe.get_all(
		"Payment Confirmation",
		filters={"sales_order": sales_order, "status": BOOKED, "payment_entry": ["is", "set"]},
		pluck="payment_entry",
	)
	return bool(
		payment_entries
		and frappe.db.exists("Payment Entry", {"name": ["in", payment_entries], "docstatus": 1})
	)


def create_invoice(sales_order):
	"""
	A submitted Sales Invoice of all the Sales Order's lines, taking the Payment Entries allocated to it, dated
	now: inserted and submitted together, so one that fails leaves no draft, nor a gap in the numbering, when
	the job rolls it back. Delivering is a separate step, with its own Delivery Note. The lines' rates are what the customer paid, so ERPNext mustn't
	write them over the Items' prices, which conduit would send to the shop.
	"""
	invoice = make_sales_invoice(sales_order.name, ignore_permissions=True)
	invoice.update_stock = 0
	invoice.set_posting_time = 0
	invoice.allocate_advances_automatically = 1
	invoice.only_include_allocated_payments = 1
	invoice.flags.ignore_permissions = True
	with without_item_price_writes():
		invoice.insert()
		invoice.submit()
	return invoice
