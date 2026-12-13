"""
A proforma for every bank transfer order (phase 1a). When the Sales Order of a shop's order is submitted, a job
after commit reads the order's gateway through conduit and, when it maps to Polish Payments Settings' bank
transfer Mode of Payment, makes a Proforma Invoice (ERPNext's own) of all its lines and submits it, which
renders it with the default proforma print format ("Faktura proforma") and attaches the PDF. Once per Sales
Order: another is made from ERPNext's own button on the Sales Order.

It is emailed to the Sales Order's contact email only while `email_customers` is ticked, the site has a
default outgoing Email Account and emails aren't muted; otherwise it is left for a person to send from its
form. A send that fails is logged and doesn't undo the proforma.
"""

import frappe
from erpnext.selling.doctype.proforma_invoice.proforma_invoice import send_proforma_email
from frappe.query_builder import Case
from frappe.utils import add_days, cint, cstr, today

from polish_payments.booking import get_unpayable_reason, order_lock
from polish_payments.payment_methods import (
	SETTINGS,
	get_bank_transfer_mode_of_payment,
	get_payment_method_map,
)
from polish_payments.proforma_print import PRINT_FORMAT

# A bank transfer that isn't paid this many days after its proforma is counted on the workspace
UNPAID_AFTER_DAYS = 7


def enqueue_proforma(doc, method=None) -> None:
	"""
	Sales Order on_submit: make its proforma after commit, when it may be a bank transfer order. The gateway
	isn't on the Sales Order, so the job reads it from the shop. A WooCommerce Order Import books the orders
	it submits, which need none.
	"""
	if frappe.flags.woocommerce_order_import or not (
		doc.get("woocommerce_server") and doc.get("woocommerce_id")
	):
		return
	if not cint(frappe.db.get_single_value(SETTINGS, "make_proformas")):
		return
	bank_transfer = get_bank_transfer_mode_of_payment()
	if not bank_transfer or not any(
		server == doc.woocommerce_server and mode == bank_transfer
		for (server, _gateway), mode in get_payment_method_map().items()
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
	then emailed if the rules allow. Its name, or None when none was made.
	"""
	with order_lock(sales_order):
		doc = frappe.get_doc("Sales Order", sales_order)
		if get_unpayable_reason(doc) or has_proforma(sales_order) or not is_bank_transfer(doc):
			return None
		proforma = create_proforma(doc)
	send_proforma(proforma.name, doc.contact_email)
	return proforma.name


def has_proforma(sales_order: str) -> bool:
	return bool(frappe.db.exists("Proforma Invoice", {"sales_order": sales_order, "docstatus": 1}))


def is_bank_transfer(sales_order) -> bool:
	"""
	Whether the Sales Order's order was placed with a gateway that maps to the bank transfer Mode of Payment,
	as the shop says now
	"""
	from polish_payments.tasks.check_payments import load_orders

	bank_transfer = get_bank_transfer_mode_of_payment()
	if not bank_transfer:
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
	savepoint = "polish_payments_proforma_email"
	frappe.db.savepoint(savepoint)
	try:
		send_proforma_email(proforma, recipient)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.log_error(
			f"Emailing proforma {proforma} failed",
			reference_doctype="Proforma Invoice",
			reference_name=proforma,
		)
		return False
	return True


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


@frappe.whitelist()
def get_unpaid_bank_transfers_card(filters: str | dict | list | None = None) -> dict:
	"""
	The workspace's Number Card of the bank transfers still unpaid a week after their proforma, which opens them
	"""
	frappe.has_permission("Proforma Invoice", "read", throw=True)
	names = get_unpaid_proformas()
	return {
		"value": len(names),
		"fieldtype": "Int",
		"route": ["List", "Proforma Invoice"],
		"route_options": {"name": ["in", names or [""]]},
	}
