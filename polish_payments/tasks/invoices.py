"""
The shop's Sales Invoices: made once a booking of the app's leaves a Sales Order paid in full, as a regular VAT
invoice that takes the order's advances.

A Sales Order's `on_change` queues the job, as ERPNext writes `advance_paid` with `db_set` when a Payment Entry
is submitted, and conduit writes the status so when the shop's order leaves `on-hold`: an On Hold Sales Order
can't be invoiced, so a paid one gets its invoice once conduit releases it. The job, under the order's lock,
checks everything again, and makes the invoice only for an order a Payment Confirmation booked.

Every invoice is made and submitted at once, in one transaction, and never left a draft: its number is final and
gapless. While Polish Payments Settings' switch "Print Fiscal Receipts Before Consumer Invoices" is on, a
consumer's order (no buyer's NIP) is invoiced only once its fiscal receipt has printed, which isn't built yet: the
job leaves it uninvoiced.

The invoice's buyer is the Sales Order's Customer, and its NIP the Customer's, so the job invoices only an order
whose Customer conduit doesn't doubt: none while conduit's flag of the Sales Order waits for a person, and none
whose Customer's NIP isn't the one the order was placed with.
"""

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe import _
from frappe.utils import cstr, flt
from woocommerce_conduit.tasks.order_customer import normalise_tax_id
from woocommerce_conduit.tasks.order_status import get_order_invoices
from woocommerce_conduit.tasks.sync import without_item_price_writes

from polish_payments.booking import get_amount_owed, order_lock
from polish_payments.sales_invoice import is_consumer, print_receipts_before_invoices

# conduit's field of the NIP the shop's order was placed with, empty when it had none
ORDER_TAX_ID_FIELD = "woocommerce_tax_id"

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
	Its name, or None when none was made. One that fails is rolled back, logged and commented on the Sales
	Order, for a person to make from it: it isn't tried again until the Sales Order changes.
	"""
	savepoint = "polish_payments_invoice"
	frappe.db.savepoint(savepoint)
	try:
		with order_lock(sales_order):
			doc = frappe.get_doc("Sales Order", sales_order)
			if reason := get_uninvoiceable_reason(doc):
				# Every other reason is a state the order leaves by itself, or one conduit's flag shows
				if reason == get_buyer_mismatch(doc):
					comment_once(
						doc,
						_(
							"Polish Payments made no Sales Invoice, as {0}. Check who bought it, and make its invoice by hand."
						).format(reason),
					)
				return None
			invoice = create_invoice(doc)
	except Exception as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.log_error(
			f"Polish Payments: the invoice of {sales_order} wasn't made",
			reference_doctype="Sales Order",
			reference_name=sales_order,
		)
		frappe.clear_messages()
		frappe.get_doc("Sales Order", sales_order).add_comment(
			"Comment",
			_("Polish Payments couldn't make its Sales Invoice: {0}. Make it from the Sales Order.").format(
				frappe.utils.strip_html(cstr(error))
			),
		)
		return None
	return invoice.name


def get_uninvoiceable_reason(sales_order) -> str | None:
	"""
	Why the app makes no invoice of a Sales Order, if it doesn't: one not submitted, On Hold, Closed or
	Completed, one that still owes anything, one invoiced already (a draft included), one no booking of the
	app's paid, one conduit flagged and no person has marked dealt with, one whose Customer's NIP isn't the
	order's, or a consumer's while the switch is on, which waits for its fiscal receipt
	"""
	if sales_order.docstatus != 1:
		return _("it isn't submitted")
	if sales_order.status in UNINVOICEABLE_STATUSES:
		return _("it is {0}").format(_(sales_order.status))
	if flt(get_amount_owed(sales_order), 2) > 0:
		return _("it isn't paid in full")
	if invoices := get_order_invoices(sales_order.name):
		return _("it is invoiced already: {0}").format(", ".join(row.name for row in invoices))
	if not is_paid_by_app(sales_order.name):
		return _("no payment of Polish Payments' pays it")
	# A flag may say the Customer isn't the buyer ("check who bought it before invoicing"), or the totals the
	# shop's. Marking it dealt with writes the Sales Order (db_set), whose on_change queues the job again.
	if sales_order.get("woocommerce_sync_issue") and not sales_order.get("woocommerce_sync_issue_checked_on"):
		return _("it has a WooCommerce sync issue, not yet marked dealt with")
	if reason := get_buyer_mismatch(sales_order):
		return reason
	# The invoice takes the Customer's NIP, as ERPNext fetches it on save
	if print_receipts_before_invoices() and is_consumer(
		frappe.db.get_value("Customer", sales_order.customer, "tax_id")
	):
		return _("its buyer has no NIP, so it is invoiced once its fiscal receipt has printed")
	return None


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
