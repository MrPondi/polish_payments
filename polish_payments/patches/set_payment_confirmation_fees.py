"""
The fee of the Payment Confirmations kept before they had one, from what Przelewy24 said (`details`)
"""

import json

import frappe

from polish_payments.przelewy24.check import parse_fee


def execute():
	for name, details in frappe.get_all(
		"Payment Confirmation",
		filters={"processor": "Przelewy24", "details": ["is", "set"], "fee": 0},
		fields=["name", "details"],
		as_list=True,
	):
		try:
			fee = parse_fee(json.loads(details).get("fee"))
		except (ValueError, AttributeError):
			continue
		if fee:
			frappe.db.set_value("Payment Confirmation", name, "fee", fee, update_modified=False)
