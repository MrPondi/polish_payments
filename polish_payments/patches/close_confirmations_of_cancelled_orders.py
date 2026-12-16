"""
The Payment Confirmations that still waited (Waiting, Needs Review) on a Sales Order cancelled before a cancel
closed them: Order Cancelled, so the cards and the daily sweep stop counting them
"""

import frappe

from polish_payments.tasks.check_payments import OPEN_STATUSES, close_confirmations


def execute():
	confirmation = frappe.qb.DocType("Payment Confirmation")
	sales_order = frappe.qb.DocType("Sales Order")
	cancelled = (
		frappe.qb.from_(confirmation)
		.join(sales_order)
		.on(sales_order.name == confirmation.sales_order)
		.select(sales_order.name)
		.distinct()
		.where((sales_order.docstatus == 2) & confirmation.status.isin(OPEN_STATUSES))
	).run(pluck=True)
	for name in cancelled:
		close_confirmations(name)
