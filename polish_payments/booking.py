"""
Booking payments, and the one registry of transaction ids every booking goes through.

Every Payment Entry the app makes carries its transaction's id in `reference_no`: Przelewy24's `orderId`,
the bank's transaction id, Credit Agricole's contract number. Before booking anything, the app looks for a
Payment Entry that isn't cancelled with that `reference_no`, compared without spaces and case, and books
nothing when there is one. A Payment Entry made by hand with a processor's id is respected the same way, and a
cancelled one frees its id, so the next run books that payment again. So every run is idempotent.
"""

import re
from contextlib import contextmanager

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe import _
from frappe.utils import cstr, flt, getdate
from frappe.utils.synchronization import filelock
from pypika.functions import Replace, Upper
from woocommerce_conduit.tasks.order_import import set_exchange_rates
from woocommerce_conduit.tasks.order_status import get_order_invoices, get_order_payment_entries
from woocommerce_conduit.tasks.sync_sales_orders import SynchroniseSalesOrder
from woocommerce_conduit.woocommerce.doctype.woocommerce_order_import_log.woocommerce_order_import_log import (
	RESULT_NEEDS_REVIEW,
	RESULT_PAID,
)

from polish_payments.payment_methods import get_mode_of_payment_account
from polish_payments.transactions import commit

# What a reference is compared without: the whitespace people type and paste
WHITESPACE = (" ", "\t", "\n", "\r", "\u00a0")
# The results of conduit's WooCommerce Order Import Log whose order the import made a Sales Order of: one it
# booked, and one it left for a person to finish by hand
IMPORTED_RESULTS = (RESULT_PAID, RESULT_NEEDS_REVIEW)


def normalise_reference(reference) -> str:
	"""
	A transaction id as the registry compares it: without whitespace, in capitals
	"""
	return re.sub(r"\s", "", cstr(reference)).upper()


def find_booked_payment(reference) -> str | None:
	"""
	The Payment Entry, draft or submitted, that books the transaction with this id, if any: the oldest, as a
	second one would be a mistake. An empty id finds none.
	"""
	reference = normalise_reference(reference)
	if not reference:
		return None
	payment_entry = frappe.qb.DocType("Payment Entry")
	stored = payment_entry.reference_no
	for character in WHITESPACE:
		stored = Replace(stored, character, "")
	found = (
		frappe.qb.from_(payment_entry)
		.select(payment_entry.name)
		.where((payment_entry.docstatus < 2) & (Upper(stored) == reference))
		.orderby(payment_entry.creation)
		.limit(1)
	).run(pluck=True)
	return found[0] if found else None


class BookingError(frappe.ValidationError):
	"""
	What doesn't add up isn't booked
	"""


@contextmanager
def order_lock(sales_order: str):
	"""
	Conduit's lock of the Sales Order's WooCommerce order, which its pulls hold while they cancel, close or amend
	the Sales Order. Commits once it is held, so the block reads what the one that held it before committed:
	MariaDB's REPEATABLE READ would otherwise keep showing the database as of the first read, maybe from before
	the wait, and a payment booked meanwhile would be booked again. Commits again before it is let go, unless the
	block raised, so the next one sees what the block did. For callers with nothing of their own left to commit:
	a job, or a button that has only read.
	"""
	lock_name = SynchroniseSalesOrder(sales_order_name=sales_order).get_lock_name()
	with filelock(lock_name, timeout=120):
		commit()
		yield
		commit()


def is_submitted(doctype: str, name: str) -> bool:
	"""
	Whether the document exists and is submitted: what a job queued after commit checks first, as it may run
	after its document was cancelled or deleted, or after the attempt that queued it was rolled back
	"""
	return frappe.db.get_value(doctype, name, "docstatus") == 1


def get_order_payments(sales_order: str) -> list[str]:
	"""
	The Payment Entries, drafts included, that pay a Sales Order directly or through its invoices
	"""
	invoices = [row.name for row in get_order_invoices(sales_order)]
	return get_order_payment_entries(sales_order, invoices)


def get_unpayable_reason(sales_order) -> str | None:
	"""
	Why the app books nothing on a Sales Order, if it doesn't: one not submitted, Closed or Completed, one
	paid already, by a Payment Entry of anyone's or a Journal Entry's advance, or one a WooCommerce Order
	Import made (`is_imported`). A Sales Order on hold can be paid.
	"""
	if sales_order.docstatus != 1:
		return _("it is cancelled") if sales_order.docstatus == 2 else _("it isn't submitted")
	if sales_order.status in ("Closed", "Completed"):
		return _("it is {0}").format(_(sales_order.status))
	if payments := get_order_payments(sales_order.name):
		return _("it is paid already: {0}").format(", ".join(payments))
	if flt(sales_order.advance_paid) > 0:
		return _("it is paid already")
	if is_imported(sales_order.name):
		return _("a WooCommerce Order Import made it, so it is finished by hand")
	return None


class ImportedOrders:
	"""
	The Sales Orders a WooCommerce Order Import made (`is_imported`), read once, for a run or a list that asks
	about many: the Sales Orders the import's log names, and the WooCommerce orders (shop, id) it made them of
	"""

	def __init__(self):
		log = frappe.qb.DocType("WooCommerce Order Import Log")
		order_import = frappe.qb.DocType("WooCommerce Order Import")
		rows = (
			frappe.qb.from_(log)
			.join(order_import)
			.on(order_import.name == log.order_import)
			.select(log.sales_order, order_import.woocommerce_server, log.woocommerce_id)
			.where(log.result.isin(IMPORTED_RESULTS))
		).run(as_dict=True)
		self.sales_orders = {row.sales_order for row in rows if row.sales_order}
		self.orders = {
			(row.woocommerce_server, cstr(row.woocommerce_id))
			for row in rows
			if row.woocommerce_server and row.woocommerce_id
		}

	def has(self, sales_order: str, woocommerce_server: str | None, woocommerce_id) -> bool:
		"""
		Whether the import made the Sales Order, or another of its WooCommerce order
		"""
		if sales_order in self.sales_orders:
			return True
		return bool(woocommerce_server and woocommerce_id) and (
			(woocommerce_server, cstr(woocommerce_id)) in self.orders
		)


def is_imported(sales_order: str) -> bool:
	"""
	Whether a WooCommerce Order Import made the Sales Order, or another of its WooCommerce order (the one an
	amendment amends): conduit's WooCommerce Order Import Log lists it, Paid or Needs Review. The app leaves
	such an order alone, whatever happens to it later: the old program invoiced it, and a person finishes by
	hand what the import couldn't. Read from the log, which stays, not from the flag
	`frappe.flags.woocommerce_order_import`, which is set only while the import runs. For one order, as under its
	lock; a list of many reads them all once (`ImportedOrders`).
	"""
	order = frappe.db.get_value(
		"Sales Order", sales_order, ["woocommerce_server", "woocommerce_id"], as_dict=True
	)
	log = frappe.qb.DocType("WooCommerce Order Import Log")
	order_import = frappe.qb.DocType("WooCommerce Order Import")
	listed = log.sales_order == sales_order
	if order and order.woocommerce_server and order.woocommerce_id:
		listed |= (order_import.woocommerce_server == order.woocommerce_server) & (
			log.woocommerce_id == cstr(order.woocommerce_id)
		)
	return bool(
		(
			frappe.qb.from_(log)
			.join(order_import)
			.on(order_import.name == log.order_import)
			.select(log.name)
			.where(log.result.isin(IMPORTED_RESULTS) & listed)
			.limit(1)
		).run()
	)


def get_order_total(sales_order) -> float:
	"""
	What the Sales Order is for, as ERPNext's Payment Entry takes it: its rounded total, unless rounding is off
	(Global Defaults' Disable Rounded Total, or the order's own), when it has none
	"""
	return flt(sales_order.get("rounded_total")) or flt(sales_order.get("grand_total"))


def get_amount_owed(sales_order) -> float:
	return get_order_total(sales_order) - flt(sales_order.get("advance_paid"))


def describe_rounding(sales_order) -> str:
	"""
	Why the Sales Order owes other than the shop's total, when ERPNext rounded it
	"""
	rounded, grand = flt(sales_order.get("rounded_total")), flt(sales_order.get("grand_total"))
	if not rounded or flt(rounded, 2) == flt(grand, 2):
		return ""
	return " " + _(
		"ERPNext rounded its total {0} to {1}: tick Disable Rounded Total in Global Defaults, so totals keep their grosze"
	).format(grand, rounded)


def book_advance_payment(
	sales_order,
	*,
	mode_of_payment: str,
	amount: float,
	paid_on,
	reference_no: str,
):
	"""
	A submitted Payment Entry from the Sales Order's Customer, an advance on it, for `amount` in its currency,
	on its Mode of Payment's account for the company, dated when the money moved, with its transaction's id.
	ERPNext keeps the Sales Order's `advance_paid`, and the invoice made later takes the advance. Call it under
	the order's lock (`order_lock`).

	Raises:
		BookingError: The registry has the id, or it doesn't add up
	"""
	if booked := find_booked_payment(reference_no):
		raise BookingError(_("Transaction {0} is booked already on {1}").format(reference_no, booked))
	account = get_mode_of_payment_account(mode_of_payment, sales_order.company)
	if not account:
		raise BookingError(
			_("Mode of Payment {0} has no account for company {1}").format(
				mode_of_payment, sales_order.company
			)
		)
	outstanding = get_amount_owed(sales_order)
	if flt(amount) <= 0 or flt(amount, 2) > flt(outstanding, 2):
		raise BookingError(
			_("{0} is more than Sales Order {1} still owes ({2})").format(
				amount, sales_order.name, outstanding
			)
			+ describe_rounding(sales_order)
		)

	paid_on = getdate(paid_on)
	payment_entry = get_payment_entry(
		"Sales Order",
		sales_order.name,
		party_amount=flt(amount),
		bank_account=account,
		reference_date=paid_on,
	)
	payment_entry.posting_date = paid_on
	set_exchange_rates(payment_entry, sales_order)
	payment_entry.mode_of_payment = mode_of_payment
	payment_entry.reference_no = reference_no
	payment_entry.reference_date = paid_on
	# get_payment_entry gives it the company's default Bank Account, which a processor's payment must not carry
	payment_entry.bank_account = payment_entry.bank = payment_entry.bank_account_no = None
	payment_entry.insert()
	payment_entry.submit()
	return payment_entry
