import frappe
from frappe.tests import IntegrationTestCase

from polish_payments.booking import find_booked_payment, normalise_reference


def add_payment_entry(reference_no, docstatus=1) -> str:
	# Only the row is looked up, so nothing is validated
	doc = frappe.get_doc(
		{
			"doctype": "Payment Entry",
			"name": frappe.generate_hash(length=12),
			"docstatus": docstatus,
			"reference_no": reference_no,
		}
	)
	doc.db_insert()
	return doc.name


class TestRegistry(IntegrationTestCase):
	def test_a_reference_is_compared_without_whitespace_and_case(self):
		self.assertEqual(normalise_reference(" ab 12\tc\n"), "AB12C")
		booked = add_payment_entry("P24 Order 123 456")
		self.assertEqual(find_booked_payment("p24order123456"), booked)
		self.assertEqual(find_booked_payment(" P24 ORDER\u00a0123456 "), booked)

	def test_a_draft_counts_and_a_cancelled_one_frees_its_id(self):
		draft = add_payment_entry("draft-7", docstatus=0)
		add_payment_entry("cancelled-7", docstatus=2)
		self.assertEqual(find_booked_payment("draft-7"), draft)
		self.assertIsNone(find_booked_payment("cancelled-7"))

	def test_an_empty_id_finds_nothing(self):
		add_payment_entry("")
		add_payment_entry(None)
		self.assertIsNone(find_booked_payment(""))
		self.assertIsNone(find_booked_payment("  "))
		self.assertIsNone(find_booked_payment(None))

	def test_another_id_is_not_found(self):
		add_payment_entry("12345")
		self.assertIsNone(find_booked_payment("1234"))
		self.assertIsNone(find_booked_payment("123456"))
