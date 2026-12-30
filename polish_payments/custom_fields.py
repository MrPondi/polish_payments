"""
The app's fields on ERPNext's doctypes, made on install and after every migrate (`install.set_up`): only those
that differ are saved.

A Sales Invoice says whether it needs a fiscal receipt, and will carry its number once printing is built
(ROADMAP.md, Fiscal receipts). Both are read-only and no-copy: only the app writes them, and an amended or
copied invoice starts without a receipt.
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# The module of the fields, so uninstalling the app removes them
MODULE = "Polish Payments"

# A Sales Invoice's fiscal_status
NOT_REQUIRED = "Not Required"
PENDING = "Pending"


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
				# consumer's draft while the switch is on, which can't be submitted.
				"fieldname": "fiscal_status",
				"label": _("Fiscal Status"),
				"fieldtype": "Select",
				"options": f"\n{NOT_REQUIRED}\n{PENDING}",
				"insert_after": "fiscal_receipt_section",
				"in_standard_filter": 1,
				**fiscal,
			},
			{
				# Not set until printing is built; ksef_bridge's plan reads it
				"fieldname": "fiscal_receipt_no",
				"label": _("Fiscal Receipt No"),
				"fieldtype": "Data",
				"insert_after": "fiscal_status",
				**fiscal,
			},
		],
	}
