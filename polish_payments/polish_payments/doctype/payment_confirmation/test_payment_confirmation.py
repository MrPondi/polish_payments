# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

IGNORE_TEST_RECORD_DEPENDENCIES = [
	"Sales Order",
	"Customer",
	"WooCommerce Server",
	"Payment Entry",
	"Currency",
]


def make_confirmation(external_id, sales_order="SAL-ORD-X"):
	return frappe.get_doc(
		{
			"doctype": "Payment Confirmation",
			"sales_order": sales_order,
			"processor": "Przelewy24",
			"external_id": external_id,
			"status": "Waiting",
		}
	)


class TestPaymentConfirmation(IntegrationTestCase):
	def test_a_transaction_has_one(self):
		make_confirmation("316000123").insert(ignore_permissions=True, ignore_links=True)
		self.assertRaises(
			frappe.ValidationError,
			make_confirmation("316000123", "SAL-ORD-Y").insert,
			ignore_permissions=True,
			ignore_links=True,
		)
		# Those without an id yet are one per check
		make_confirmation(None).insert(ignore_permissions=True, ignore_links=True)
		make_confirmation(None).insert(ignore_permissions=True, ignore_links=True)
