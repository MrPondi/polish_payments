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

from polish_payments.payment_methods import get_mode_of_payment_account

# What a reference is compared without: the whitespace people type and paste
WHITESPACE = (" ", "\t", "\n", "\r", "\u00a0")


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
	the Sales Order
	"""
	lock_name = SynchroniseSalesOrder(sales_order_name=sales_order).get_lock_name()
	with filelock(lock_name, timeout=120):
		yield


def get_order_payments(sales_order: str) -> list[str]:
	"""
	The Payment Entries, drafts included, that pay a Sales Order directly or through its invoices
	"""
	invoices = [row.name for row in get_order_invoices(sales_order)]
	return get_order_payment_entries(sales_order, invoices)


def get_unpayable_reason(sales_order) -> str | None:
	"""
	Why the app books nothing on a Sales Order, if it doesn't: one not submitted, Closed or Completed, or one
	paid already, by a Payment Entry of anyone's or a Journal Entry's advance. A Sales Order on hold can be
	paid.
	"""
	if sales_order.docstatus != 1:
		return _("it is cancelled") if sales_order.docstatus == 2 else _("it isn't submitted")
	if sales_order.status in ("Closed", "Completed"):
		return _("it is {0}").format(_(sales_order.status))
	if payments := get_order_payments(sales_order.name):
		return _("it is paid already: {0}").format(", ".join(payments))
	if flt(sales_order.advance_paid) > 0:
		return _("it is paid already")
	return None


def book_advance_payment(
	sales_order,
	*,
	mode_of_payment: str,
	amount: float,
	paid_on,
	reference_no: str,
	bank_account: str | None = None,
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
	outstanding = flt(sales_order.grand_total) - flt(sales_order.advance_paid)
	if flt(amount) <= 0 or flt(amount, 2) > flt(outstanding, 2):
		raise BookingError(
			_("{0} is more than Sales Order {1} still owes ({2})").format(
				amount, sales_order.name, outstanding
			)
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
	payment_entry.bank_account = bank_account
	if bank_account:
		payment_entry.set_bank_account_data()
	else:
		payment_entry.bank = payment_entry.bank_account_no = None
	payment_entry.insert()
	payment_entry.submit()
	return payment_entry
