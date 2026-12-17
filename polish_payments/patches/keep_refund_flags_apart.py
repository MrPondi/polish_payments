"""
The Refunded flags raised before the refund's message and mark were kept apart from the issue's
(`refund_message`, `refund_checked_on`): a refund a person marked dealt with stays so
"""

import frappe


def execute():
	for name, message, checked_on in frappe.get_all(
		"Payment Confirmation",
		filters={"issue": "Refunded", "refund_message": ["is", "not set"]},
		fields=["name", "issue_message", "issue_checked_on"],
		as_list=True,
	):
		frappe.db.set_value(
			"Payment Confirmation",
			name,
			{"refund_message": message, "refund_checked_on": checked_on},
			update_modified=False,
		)
