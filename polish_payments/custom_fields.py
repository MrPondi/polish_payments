"""
The app's fields on ERPNext's doctypes, made on install and after every migrate (`install.set_up`): only those
that differ are saved.

A Sales Invoice's fiscal state is on the invoice itself, in no other doctype, as the invoice may not properly
exist without its receipt (ROADMAP.md, Fiscal receipts). Everything is read-only and no-copy: only the app
writes it, and an amended or copied invoice starts without a receipt.
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# The module of the fields, so uninstalling the app removes them
MODULE = "Polish Payments"

# A Sales Invoice's fiscal_status
NOT_REQUIRED = "Not Required"
PENDING = "Pending"
PRINTED = "Printed"
UNCERTAIN = "Uncertain"
FAILED = "Failed"
FISCAL_STATUSES = (NOT_REQUIRED, PENDING, PRINTED, UNCERTAIN, FAILED)
# Why the last print failed, which the fiscal printer app's banner shows
FAILURE_CATEGORIES = ("Invalid Invoice", "Printer Failed", "Not Tried")


def _(text: str) -> str:
	"""Marks a label for translation. It is stored as it is, and Frappe translates it where it shows it."""
	return text


def make_custom_fields() -> None:
	create_custom_fields(get_custom_fields())


def get_custom_fields() -> dict[str, list[dict]]:
	# Written only by the app, kept through the submit, and never copied to another invoice
	fiscal = {"read_only": 1, "no_copy": 1, "allow_on_submit": 1, "print_hide": 1, "module": MODULE}
	return {
		"Sales Invoice": [
			{
				# First in the More Info tab, shown only for an invoice that needs a receipt
				"fieldname": "fiscal_receipt_section",
				"label": _("Fiscal Receipt"),
				"fieldtype": "Section Break",
				"insert_after": "more_info_tab",
				"collapsible": 1,
				"depends_on": f"eval:doc.fiscal_status && doc.fiscal_status != '{NOT_REQUIRED}'",
				"module": MODULE,
			},
			{
				# Not Required: the buyer has a NIP, a return, or submitted with the switch off. Pending: a
				# consumer's draft while the switch is on, printed when submitted.
				"fieldname": "fiscal_status",
				"label": _("Fiscal Status"),
				"fieldtype": "Select",
				"options": "\n" + "\n".join(FISCAL_STATUSES),
				"insert_after": "fiscal_receipt_section",
				"in_standard_filter": 1,
				**fiscal,
			},
			{
				"fieldname": "fiscal_receipt_no",
				"label": _("Fiscal Receipt No"),
				"fieldtype": "Data",
				"insert_after": "fiscal_status",
				**fiscal,
			},
			{
				# The printer's unique number
				"fieldname": "fiscal_printer_id",
				"label": _("Fiscal Printer ID"),
				"fieldtype": "Data",
				"insert_after": "fiscal_receipt_no",
				**fiscal,
			},
			{
				"fieldname": "fiscal_printed_at",
				"label": _("Fiscal Receipt Printed At"),
				"fieldtype": "Datetime",
				"insert_after": "fiscal_printer_id",
				**fiscal,
			},
			{
				"fieldname": "fiscal_column_break",
				"fieldtype": "Column Break",
				"insert_after": "fiscal_printed_at",
				"module": MODULE,
			},
			{
				"fieldname": "fiscal_failure_category",
				"label": _("Fiscal Failure Category"),
				"fieldtype": "Select",
				"options": "\n" + "\n".join(FAILURE_CATEGORIES),
				"insert_after": "fiscal_column_break",
				**fiscal,
			},
			{
				# The last message, the printer's error included
				"fieldname": "fiscal_message",
				"label": _("Fiscal Message"),
				"fieldtype": "Small Text",
				"insert_after": "fiscal_failure_category",
				**fiscal,
			},
			{
				# The exchange with the printer at the last attempt, as the fiscal printer app logged it
				"fieldname": "fiscal_log",
				"label": _("Fiscal Printer Log"),
				"fieldtype": "Long Text",
				"insert_after": "fiscal_message",
				**fiscal,
			},
		],
	}
