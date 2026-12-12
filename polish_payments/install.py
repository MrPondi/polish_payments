import frappe

from polish_payments.payment_methods import SETTINGS, make_clearing_accounts, make_modes_of_payment
from polish_payments.processors import PROCESSORS


def after_install():
	set_up()


def after_migrate():
	# A company or a shop added since gets its clearing accounts, and a settings field added since its default
	set_up()


def set_up() -> None:
	"""
	What the app needs, made when missing and never changed once a person has set it: the Modes of Payment,
	the settings' defaults (which preset each settings page's Mode of Payment to the one made), the processors'
	clearing accounts, and ERPNext's Proforma Invoice
	"""
	make_modes_of_payment()
	for doctype in (SETTINGS, *(processor.settings_doctype for processor in PROCESSORS)):
		set_settings_defaults(doctype)
	make_clearing_accounts()
	enable_proformas()


def set_settings_defaults(doctype: str) -> None:
	"""
	Store the default of each field of a Single that has nothing stored. Frappe gives a Single its defaults
	only while nothing of it is stored (`Document.load_from_db`), while `get_single_value` reads what is
	stored, so a setting never saved would read empty. That also gives a field added later its default,
	without a patch.

	A field a person emptied keeps its empty value: the Single's save stores every field, empty ones
	included, so it isn't filled in again.
	"""
	stored = frappe.db.get_singles_dict(doctype)
	defaults = {
		df.fieldname: df.default
		for df in frappe.get_meta(doctype).fields
		if df.default and not df.is_virtual and df.fieldname not in stored
	}
	if defaults:
		frappe.db.set_single_value(doctype, defaults, update_modified=False)


def enable_proformas() -> None:
	"""
	ERPNext's Proforma Invoice throws unless Selling Settings enable it
	"""
	if not frappe.db.get_single_value("Selling Settings", "enable_proforma_invoice"):
		frappe.db.set_single_value("Selling Settings", "enable_proforma_invoice", 1)
