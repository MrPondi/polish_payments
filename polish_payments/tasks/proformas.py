"""
A proforma for every bank transfer order (phase 1a). When the Sales Order of a shop's order is submitted, a job
after commit takes the order's gateway (conduit's id on the Sales Order, else the shop's) and, when it maps to Polish Payments Settings' bank
transfer Mode of Payment, makes a Proforma Invoice (ERPNext's own) of all its lines and submits it, which
renders it with the default proforma print format ("Faktura proforma") and attaches the PDF. Once per Sales
Order: another is made from ERPNext's own button on the Sales Order. When the lines of a Sales Order still
unpaid change after its proforma (conduit's Update Items), the proforma is cancelled and made again. When an
unpaid Sales Order is cancelled, its proformas are cancelled with it; a paid one's cancel is refused, saying so.

It is emailed to the Sales Order's contact email only while `email_customers` is ticked, the site has a
default outgoing Email Account and emails aren't muted; otherwise it is left for a person to send from its
form. A send that fails is logged and doesn't undo the proforma.

A bank transfer order whose job failed or never ran is queued again by the daily sweep
(`enqueue_missing_proformas`), and counted on the Unpaid Bank Transfers card once a day has passed.
"""

import frappe
from erpnext.selling.doctype.proforma_invoice.proforma_invoice import send_proforma_email
from frappe import _
from frappe.query_builder import Case
from frappe.utils import add_days, add_to_date, cint, cstr, flt, now_datetime, today

from polish_payments.booking import (
	ImportedOrders,
	get_order_payments,
	get_unpayable_reason,
	is_submitted,
	order_lock,
)
from polish_payments.live import skip_unless_live
from polish_payments.payment_methods import (
	GATEWAY_ID_FIELD,
	SETTINGS,
	get_bank_transfer_mode_of_payment,
	get_payment_method_map,
	get_stored_gateway,
	has_stored_gateways,
)
from polish_payments.proforma_print import PRINT_FORMAT
from polish_payments.transactions import savepoint

# A bank transfer that isn't paid this many days after its proforma is counted on the workspace
UNPAID_AFTER_DAYS = 7
# The daily sweep makes the proformas that are missing only of the Sales Orders made this many days ago at most
RETRY_PROFORMAS_FOR_DAYS = 7


def enqueue_proforma(doc, method=None) -> None:
	"""
	Sales Order on_submit: make its proforma after commit, when it may be a bank transfer order: its gateway
	maps to the bank transfer Mode of Payment, or, when conduit keeps none on the Sales Order, some gateway of
	its shop does (the job reads the order's from the shop). A WooCommerce Order Import books the orders it
	submits, which need none.
	"""
	if frappe.flags.woocommerce_order_import or not (
		doc.get("woocommerce_server") and doc.get("woocommerce_id")
	):
		return
	if not cint(frappe.db.get_single_value(SETTINGS, "make_proformas")):
		return
	bank_transfer = get_bank_transfer_mode_of_payment()
	if not bank_transfer:
		return
	method_map = get_payment_method_map()
	if gateway := get_stored_gateway(doc):
		if method_map.get((doc.woocommerce_server, gateway)) != bank_transfer:
			return
	elif not any(
		server == doc.woocommerce_server and mode == bank_transfer
		for (server, _gateway), mode in method_map.items()
	):
		return
	frappe.enqueue(
		"polish_payments.tasks.proformas.make_proforma",
		queue="long",
		job_id=f"polish_payments_proforma::{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		sales_order=doc.name,
	)


def make_proforma(sales_order: str) -> str | None:
	"""
	Background job: the proforma of a bank transfer order's Sales Order, made and submitted unless it has one,
	then emailed if the rules allow: not for one that takes no payment (`get_unpayable_reason`: paid, closed, or
	made by a WooCommerce Order Import). Its name, or None when none was made.
	"""
	# The job may outlive its Sales Order, or have been queued by an attempt that was rolled back since
	if not is_submitted("Sales Order", sales_order):
		return None
	with order_lock(sales_order):
		doc = frappe.get_doc("Sales Order", sales_order)
		if get_unpayable_reason(doc) or has_proforma(sales_order) or not is_bank_transfer(doc):
			return None
		proforma = create_proforma(doc)
	send_proforma(proforma.name, doc.contact_email)
	return proforma.name


def enqueue_proforma_update(doc, method=None) -> None:
	"""
	Sales Order on_update_after_submit (Update Items, which conduit runs when the shop's order changes): make
	its proforma again after commit, when the lines differ from those of its proforma
	"""
	if frappe.flags.woocommerce_order_import or not cint(
		frappe.db.get_single_value(SETTINGS, "make_proformas")
	):
		return
	proforma = get_replaceable_proforma(doc.name)
	if not proforma or not proforma_differs(proforma, doc):
		return
	frappe.enqueue(
		"polish_payments.tasks.proformas.remake_proforma",
		queue="long",
		job_id=f"polish_payments_proforma_update::{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		sales_order=doc.name,
	)


def remake_proforma(sales_order: str) -> str | None:
	"""
	Background job: the proforma of a Sales Order whose lines changed, made again: the old one cancelled, a new
	one of all its lines submitted, and emailed if the rules allow. Only while nothing pays the order, as a
	customer who paid has used the old number. Its name, or None when none was made.
	"""
	if not is_submitted("Sales Order", sales_order):
		return None
	with order_lock(sales_order):
		doc = frappe.get_doc("Sales Order", sales_order)
		old = get_replaceable_proforma(sales_order)
		if not old or get_unpayable_reason(doc) or not proforma_differs(old, doc):
			return None
		old = frappe.get_doc("Proforma Invoice", old)
		old.flags.ignore_permissions = True
		old.cancel()
		proforma = create_proforma(doc)
		doc.add_comment(
			"Info",
			frappe._("Proforma {0} replaces {1}, as the order's lines changed").format(
				frappe.bold(proforma.name), frappe.bold(old.name)
			),
		)
	send_proforma(proforma.name, doc.contact_email)
	return proforma.name


def get_replaceable_proforma(sales_order: str) -> str | None:
	"""
	The proforma that is made again when the Sales Order's lines change: its only submitted one, of all its
	lines by quantity, as the app makes them. Several, or one by amount, are a person's, left to them.
	"""
	proformas = frappe.get_all(
		"Proforma Invoice",
		filters={"sales_order": sales_order, "docstatus": 1},
		fields=["name", "based_on"],
		limit=2,
	)
	if len(proformas) == 1 and proformas[0].based_on == "Quantity":
		return proformas[0].name
	return None


def proforma_differs(proforma: str, sales_order) -> bool:
	"""
	Whether a proforma's lines (each Sales Order line, its quantity and rate) and total aren't the Sales
	Order's any more
	"""
	lines = {
		row.so_detail: (flt(row.qty), flt(row.rate, 2))
		for row in frappe.get_all(
			"Proforma Invoice Item", filters={"parent": proforma}, fields=["so_detail", "qty", "rate"]
		)
	}
	if lines != {row.name: (flt(row.qty), flt(row.rate, 2)) for row in sales_order.items}:
		return True
	grand_total = flt(frappe.db.get_value("Proforma Invoice", proforma, "grand_total"), 2)
	# Set when its PDF is made
	return bool(grand_total) and grand_total != flt(sales_order.grand_total, 2)


def has_proforma(sales_order: str) -> bool:
	return bool(frappe.db.exists("Proforma Invoice", {"sales_order": sales_order, "docstatus": 1}))


def is_bank_transfer(sales_order) -> bool:
	"""
	Whether the Sales Order's order was placed with a gateway that maps to the bank transfer Mode of Payment:
	the gateway conduit keeps on the Sales Order, else as the shop says now
	"""
	from polish_payments.tasks.check_payments import load_orders

	bank_transfer = get_bank_transfer_mode_of_payment()
	if not bank_transfer:
		return False
	if gateway := get_stored_gateway(sales_order):
		return get_payment_method_map().get((sales_order.woocommerce_server, gateway)) == bank_transfer
	# The shop isn't read from a site that may not call real services: a person makes the proforma there
	if skip_unless_live(f"The proforma of {sales_order.name}, whose gateway only the shop knows,"):
		return False
	wc_order = load_orders(sales_order.woocommerce_server, [sales_order.woocommerce_id], []).get(
		cstr(sales_order.woocommerce_id)
	)
	if not wc_order:
		return False
	gateway = cstr(wc_order.get("payment_method")).strip()
	return get_payment_method_map().get((sales_order.woocommerce_server, gateway)) == bank_transfer


def create_proforma(sales_order):
	"""
	A submitted Proforma Invoice of all the Sales Order's lines, printed with the default proforma print format
	"""
	proforma = frappe.new_doc("Proforma Invoice")
	proforma.sales_order = sales_order.name
	proforma.based_on = "Quantity"
	proforma.print_format = (
		frappe.db.get_single_value("Selling Settings", "default_proforma_print_format") or PRINT_FORMAT
	)
	for item in sales_order.items:
		proforma.append("items", {"so_detail": item.name, "qty": item.qty, "description": item.description})
	proforma.flags.ignore_permissions = True
	proforma.insert()
	proforma.submit()
	return proforma


def get_submitted_proformas(sales_order: str) -> list[str]:
	return frappe.get_all(
		"Proforma Invoice",
		filters={"sales_order": sales_order, "docstatus": 1},
		order_by="creation asc",
		pluck="name",
	)


def get_order_payment_names(sales_order) -> list[str]:
	"""
	What pays a Sales Order, by name: its Payment Entries, drafts included, directly or through its invoices,
	and else, when only its `advance_paid` says it is paid (a Journal Entry's advance), the order itself
	"""
	if payments := get_order_payments(sales_order.name):
		return payments
	return [sales_order.name] if flt(sales_order.advance_paid) > 0 else []


def refuse_cancel_of_paid_proforma(sales_order) -> None:
	"""
	Sales Order before_cancel: a submitted proforma of an order something pays stays, as the customer paid on its
	number, so the cancel is refused, saying so: a person settles the payment, and cancels the proforma by hand
	to cancel the order anyway. An unpaid order's proformas are cancelled with it (`cancel_unpaid_proformas`).
	Read before ERPNext's on_cancel, which may unlink the order's advances (Accounts Settings' "Unlink Advance
	Payment on Cancellation of Order"). A cancel told to ignore links is let through, its proformas left.
	"""
	payments = get_order_payment_names(sales_order)
	sales_order.flags.polish_payments_paid = bool(payments)
	if sales_order.flags.ignore_links or not payments:
		return
	if proformas := get_submitted_proformas(sales_order.name):
		frappe.throw(
			_(
				"Sales Order {0} is paid ({1}), so its proforma {2} isn't cancelled with it: the customer paid on its number. Settle the payment first; to cancel the order anyway, cancel the proforma by hand."
			).format(sales_order.name, ", ".join(payments), ", ".join(proformas)),
			title=_("The order's proforma was paid"),
		)


def cancel_unpaid_proformas(sales_order) -> list[str]:
	"""
	Sales Order on_cancel: its submitted proformas cancelled with it while nothing pays it, so Frappe's check of
	the documents that link to it doesn't refuse the cancel (conduit's, when the shop's order is cancelled, or a
	person's). Those of a paid order stay (`refuse_cancel_of_paid_proforma`). The names cancelled.
	"""
	paid = sales_order.flags.get("polish_payments_paid")
	if paid is None:
		paid = bool(get_order_payment_names(sales_order))
	if paid:
		return []
	cancelled = []
	for name in get_submitted_proformas(sales_order.name):
		proforma = frappe.get_doc("Proforma Invoice", name)
		proforma.flags.ignore_permissions = True
		proforma.cancel()
		cancelled.append(name)
	if cancelled:
		sales_order.add_comment(
			"Info",
			_("Proforma {0} cancelled with the order").format(", ".join(frappe.bold(n) for n in cancelled)),
		)
	return cancelled


def can_email_customers() -> bool:
	return bool(
		cint(frappe.db.get_single_value(SETTINGS, "email_customers"))
		and not frappe.are_emails_muted()
		and frappe.db.exists("Email Account", {"default_outgoing": 1, "enable_outgoing": 1})
	)


def send_proforma(proforma: str, recipient: str | None) -> bool:
	"""
	Email a proforma to the customer, if the rules allow. Whether it was sent.
	"""
	if not recipient or not can_email_customers():
		return False
	try:
		with savepoint("polish_payments_proforma_email"):
			send_proforma_email(proforma, recipient)
	except Exception:
		frappe.log_error(
			f"Emailing proforma {proforma} failed",
			reference_doctype="Proforma Invoice",
			reference_name=proforma,
		)
		return False
	return True


def enqueue_missing_proformas() -> None:
	"""
	The daily sweep: queue `make_proforma` again for the bank transfer orders that have no proforma, as their
	job failed or never ran. It makes one only where it still should, so a job queued twice does no harm. One
	that fails again is logged, as every failed job is.
	"""
	for sales_order in get_orders_without_proforma():
		frappe.enqueue(
			"polish_payments.tasks.proformas.make_proforma",
			queue="long",
			job_id=f"polish_payments_proforma::{sales_order}",
			deduplicate=True,
			sales_order=sales_order,
		)


def get_orders_without_proforma(created_before=None) -> list[str]:
	"""
	The Sales Orders of bank transfer orders that `make_proforma` would make a proforma of and that have none,
	while Polish Payments Settings' `make_proformas` is ticked: submitted, of a shop, made within
	RETRY_PROFORMAS_FOR_DAYS (so turning `make_proformas` on, or a new conduit filling in the gateways, doesn't
	email a proforma to every customer of the past weeks), not On Hold, Closed or Completed, whose gateway conduit
	keeps on them maps to the bank transfer Mode of Payment, without a proforma of any docstatus (one a person
	cancelled, or left a draft, is theirs), and taking payment: nothing pays them, and no WooCommerce Order Import
	made them. Those whose gateway only the shop knows are left out, as the shop isn't read for them every day.
	`created_before`: only Sales Orders made before then.
	"""
	bank_transfer = get_bank_transfer_mode_of_payment()
	if not (
		bank_transfer
		and has_stored_gateways()
		and cint(frappe.db.get_single_value(SETTINGS, "make_proformas"))
	):
		return []
	gateways = {
		(server, gateway)
		for (server, gateway), mode in get_payment_method_map().items()
		if mode == bank_transfer
	}
	if not gateways:
		return []
	sales_order = frappe.qb.DocType("Sales Order")
	proforma = frappe.qb.DocType("Proforma Invoice")
	with_proforma = frappe.qb.from_(proforma).select(proforma.sales_order).distinct()
	query = (
		frappe.qb.from_(sales_order)
		.select(
			sales_order.name,
			sales_order.advance_paid,
			sales_order.woocommerce_server,
			sales_order.woocommerce_id,
			getattr(sales_order, GATEWAY_ID_FIELD),
		)
		.where(
			(sales_order.docstatus == 1)
			& sales_order.status.notin(["On Hold", "Closed", "Completed"])
			& sales_order.woocommerce_server.isin(sorted({server for server, _gateway in gateways}))
			& sales_order.woocommerce_id.isnotnull()
			& (sales_order.woocommerce_id != "")
			& (sales_order.creation >= add_to_date(now_datetime(), days=-RETRY_PROFORMAS_FOR_DAYS))
			& (sales_order.advance_paid <= 0)
			& sales_order.name.notin(with_proforma)
		)
		.orderby(sales_order.name)
	)
	if created_before:
		query = query.where(sales_order.creation < created_before)
	rows = [
		row
		for row in query.run(as_dict=True)
		if (row.woocommerce_server, get_stored_gateway(row)) in gateways
	]
	if not rows:
		return []
	imported = ImportedOrders()
	return [
		row.name
		for row in rows
		if not imported.has(row.name, row.woocommerce_server, row.woocommerce_id)
		and not get_order_payments(row.name)
	]


def get_unpaid_proformas() -> list[str]:
	"""
	The submitted proformas, older than UNPAID_AFTER_DAYS, whose Sales Order is still open and not paid in full
	"""
	proforma = frappe.qb.DocType("Proforma Invoice")
	sales_order = frappe.qb.DocType("Sales Order")
	return (
		frappe.qb.from_(proforma)
		.join(sales_order)
		.on(sales_order.name == proforma.sales_order)
		.select(proforma.name)
		.distinct()
		.where(
			(proforma.docstatus == 1)
			& (proforma.proforma_date <= add_days(today(), -UNPAID_AFTER_DAYS))
			& (sales_order.docstatus == 1)
			& (sales_order.status.notin(["Closed", "Completed"]))
			# What it owes as ERPNext takes it (booking.get_order_total): its rounded total, if it has one
			& (
				sales_order.advance_paid
				< Case()
				.when(sales_order.rounded_total > 0, sales_order.rounded_total)
				.else_(sales_order.grand_total)
			)
		)
	).run(pluck=True)


def get_unpaid_bank_transfers() -> list[str]:
	"""
	The Sales Orders of the bank transfers a person may have to chase: those still unpaid a week after their
	proforma, and those without a proforma a day after they were made, which the daily sweep's retry hasn't
	mended
	"""
	unpaid = frappe.get_all(
		"Proforma Invoice", filters={"name": ["in", get_unpaid_proformas() or [""]]}, pluck="sales_order"
	)
	without = get_orders_without_proforma(created_before=add_to_date(now_datetime(), days=-1))
	return sorted({*unpaid, *without})


@frappe.whitelist()
def get_unpaid_bank_transfers_card(filters: str | dict | list | None = None) -> dict:
	"""
	The workspace's Number Card of the bank transfers a person may have to chase (`get_unpaid_bank_transfers`),
	which opens their Sales Orders
	"""
	frappe.has_permission("Proforma Invoice", "read", throw=True)
	if not frappe.has_permission("Sales Order", "read"):
		# Who can't open Sales Orders sees the unpaid proformas only, in their own list
		names = get_unpaid_proformas()
		return {
			"value": len(names),
			"fieldtype": "Int",
			"route": ["List", "Proforma Invoice"],
			"route_options": {"name": ["in", names or [""]]},
		}
	names = get_unpaid_bank_transfers()
	return {
		"value": len(names),
		"fieldtype": "Int",
		"route": ["List", "Sales Order"],
		"route_options": {"name": ["in", names or [""]]},
	}
