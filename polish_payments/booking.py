"""
Booking payments, and the one registry of transaction ids every booking goes through.

Every Payment Entry the app makes carries its transaction's id in `reference_no`: Przelewy24's `orderId`,
the bank's transaction id, Credit Agricole's contract number. Before booking anything, the app looks for a
Payment Entry that isn't cancelled with that `reference_no`, compared without spaces and case, and books
nothing when there is one. A Payment Entry made by hand with a processor's id is respected the same way, and a
cancelled one frees its id, so the next run books that payment again. So every run is idempotent.
"""

import re

import frappe
from frappe.utils import cstr
from pypika.functions import Replace, Upper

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
