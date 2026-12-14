from unittest.mock import patch

import frappe
from frappe.utils import getdate, today

from polish_payments.booking import book_advance_payment
from polish_payments.payment_methods import PRZELEWY24, SETTINGS
from polish_payments.tasks import check_payments, invoices
from polish_payments.tasks.invoices import enqueue_invoice, get_uninvoiceable_reason, make_invoice
from polish_payments.tasks.test_check_payments import CheckCase


class TestInvoices(CheckCase):
	def setUp(self):
		super().setUp()
		# The jobs queued after commit, which a test never reaches: it calls the job itself
		self.enqueue = patch.object(frappe, "enqueue").start()
		self.addCleanup(patch.stopall)

	def queued_invoices(self) -> list[str]:
		return [
			call.kwargs["sales_order"]
			for call in self.enqueue.call_args_list
			if call.args and call.args[0] == "polish_payments.tasks.invoices.make_invoice"
		]

	def test_a_paid_order_is_invoiced_and_the_invoice_takes_its_payment(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertIn(sales_order.name, self.queued_invoices())

		payment = self.get_confirmation(sales_order.name).payment_entry
		invoice = frappe.get_doc("Sales Invoice", make_invoice(sales_order.name))
		self.assertEqual(invoice.docstatus, 1)
		self.assertEqual(
			[(row.reference_name, row.allocated_amount) for row in invoice.advances], [(payment, 1234.5)]
		)
		self.assertEqual(invoice.outstanding_amount, 0)
		self.assertEqual(getdate(invoice.posting_date), getdate(today()))
		self.assertFalse(invoice.update_stock)
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "per_billed"), 100)
		# ERPNext moves the payment's reference from the order to the invoice
		self.assertEqual(
			frappe.get_all(
				"Payment Entry Reference",
				filters={"parent": payment},
				fields=["reference_doctype", "reference_name"],
			),
			[{"reference_doctype": "Sales Invoice", "reference_name": invoice.name}],
		)

	def test_an_invoiced_order_gets_no_second_invoice(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		first = make_invoice(sales_order.name)
		self.assertTrue(first)
		self.assertIsNone(make_invoice(sales_order.name))

	def test_an_order_on_hold_is_invoiced_once_released(self):
		sales_order = self.add_order()
		sales_order.update_status("On Hold")
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertNotIn(sales_order.name, self.queued_invoices())
		self.assertIsNone(make_invoice(sales_order.name))

		# conduit releases it when the shop's order leaves on-hold
		sales_order.reload()
		sales_order.update_status("Draft")
		self.assertIn(sales_order.name, self.queued_invoices())
		self.assertTrue(make_invoice(sales_order.name))

	def test_an_order_paid_by_hand_is_left_to_people(self):
		sales_order = self.add_order()
		book_advance_payment(
			sales_order,
			mode_of_payment=PRZELEWY24,
			amount=1234.5,
			paid_on=today(),
			reference_no="BY-HAND-7001",
		)
		sales_order.reload()
		self.assertEqual(get_uninvoiceable_reason(sales_order), "no payment of Polish Payments' pays it")
		self.assertIsNone(make_invoice(sales_order.name))

	def test_an_order_paid_in_part_is_not_invoiced(self):
		sales_order = self.add_order()
		book_advance_payment(
			sales_order, mode_of_payment=PRZELEWY24, amount=100, paid_on=today(), reference_no="PART-7001"
		)
		sales_order.reload()
		self.assertNotIn(sales_order.name, self.queued_invoices())
		self.assertEqual(get_uninvoiceable_reason(sales_order), "it isn't paid in full")

	def test_an_order_import_invoices_its_own_orders(self):
		sales_order = self.add_order()
		sales_order.db_set("advance_paid", sales_order.grand_total)
		self.enqueue.reset_mock()
		frappe.flags.woocommerce_order_import = True
		try:
			enqueue_invoice(sales_order)
		finally:
			frappe.flags.woocommerce_order_import = False
		self.assertNotIn(sales_order.name, self.queued_invoices())

	def test_an_invoice_that_fails_is_logged_and_commented_for_a_person(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		with patch.object(
			invoices, "create_invoice", side_effect=frappe.ValidationError("No income account")
		):
			self.assertIsNone(make_invoice(sales_order.name))
		frappe.log_error.assert_called()
		comments = frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Sales Order", "reference_name": sales_order.name},
			pluck="content",
		)
		self.assertTrue(any("No income account" in comment for comment in comments), comments)
		self.assertTrue(frappe.db.exists("Payment Confirmation", {"sales_order": sales_order.name}))

	def test_while_the_switch_is_on_a_consumers_order_waits_for_its_receipt_without_a_draft(self):
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 1)
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assertIsNone(make_invoice(sales_order.name))
		# No draft takes an invoice number
		self.assertFalse(frappe.get_all("Sales Invoice Item", filters={"sales_order": sales_order.name}))
		self.assertEqual(
			get_uninvoiceable_reason(frappe.get_doc("Sales Order", sales_order.name)),
			"its buyer has no NIP, so it is invoiced once its fiscal receipt has printed",
		)

	def test_while_the_switch_is_on_a_companys_invoice_is_submitted(self):
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 1)
		sales_order = self.add_order()
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", "PL5260250995")
		check_payments.check_payments()
		invoice = frappe.get_doc("Sales Invoice", make_invoice(sales_order.name))
		self.assertEqual(invoice.tax_id, "PL5260250995")
		self.assertEqual(invoice.docstatus, 1)
