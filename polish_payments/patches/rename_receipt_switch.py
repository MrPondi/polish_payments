"""
Polish Payments Settings' switch, renamed when consumer invoices stopped waiting as drafts: its value carried over
"""

import frappe

SETTINGS = "Polish Payments Settings"
OLD = "consumer_invoices_as_drafts"
NEW = "print_receipts_before_invoices"


def execute():
	singles = frappe.qb.DocType("Singles")
	stored = (
		frappe.qb.from_(singles)
		.select(singles.value)
		.where((singles.doctype == SETTINGS) & (singles.field == OLD))
	).run(pluck=True)
	if not stored:
		return
	frappe.db.delete("Singles", {"doctype": SETTINGS, "field": OLD})
	frappe.db.set_single_value(SETTINGS, NEW, stored[0])
