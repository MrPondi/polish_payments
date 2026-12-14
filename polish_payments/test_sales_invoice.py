from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

from polish_payments.custom_fields import NOT_REQUIRED, PENDING, PRINTED
from polish_payments.payment_methods import SETTINGS
from polish_payments.sales_invoice import needs_receipt
from polish_payments.tests.fixtures import make_fiscal_year, make_sales_order

DRAFTED_ON = add_days(today(), -3)


class TestDatedWhenSubmitted(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("dated_when_submitted")
		self.addCleanup(frappe.db.rollback, save_point="dated_when_submitted")
		make_fiscal_year(DRAFTED_ON)
		make_fiscal_year(today())

	def make_draft(self):
		"""
		An invoice drafted days ago, dated then by hand, due that day
		"""
		sales_order = make_sales_order(woocommerce_id=None, transaction_date=DRAFTED_ON)
		invoice = make_sales_invoice(sales_order.name)
		invoice.set_posting_time = 1
		invoice.posting_date = DRAFTED_ON
		invoice.due_date = DRAFTED_ON
		invoice.payment_schedule = []
		invoice.insert()
		self.assertEqual(getdate(invoice.posting_date), getdate(DRAFTED_ON))
		return invoice

	def test_a_draft_of_an_earlier_day_is_dated_and_due_when_submitted(self):
		invoice = self.make_draft()
		invoice.submit()
		self.assertEqual(getdate(invoice.posting_date), getdate(today()))
		self.assertFalse(invoice.set_posting_time)
		self.assertGreaterEqual(getdate(invoice.due_date), getdate(today()))
		self.assertTrue(all(getdate(row.due_date) >= getdate(today()) for row in invoice.payment_schedule))

	def test_saving_a_draft_keeps_its_date(self):
		invoice = self.make_draft()
		invoice.remarks = "Changed"
		invoice.save()
		self.assertEqual(getdate(invoice.posting_date), getdate(DRAFTED_ON))

	def test_an_order_imports_invoice_keeps_the_date_it_was_paid(self):
		invoice = self.make_draft()
		frappe.flags.woocommerce_order_import = True
		try:
			invoice.submit()
		finally:
			frappe.flags.woocommerce_order_import = False
		self.assertEqual(getdate(invoice.posting_date), getdate(DRAFTED_ON))


class TestConsumerInvoiceSwitch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("consumer_invoice_switch")
		self.addCleanup(frappe.db.rollback, save_point="consumer_invoice_switch")
		make_fiscal_year(today())
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 1)

	def make_draft(self, tax_id=None):
		sales_order = make_sales_order(woocommerce_id=None)
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", tax_id)
		invoice = make_sales_invoice(sales_order.name)
		invoice.insert()
		return invoice

	def test_a_consumers_invoice_isnt_submitted_without_its_receipt(self):
		invoice = self.make_draft()
		self.assertTrue(needs_receipt(invoice))
		with self.assertRaisesRegex(frappe.ValidationError, "no fiscal printer app is installed"):
			invoice.submit()
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 0)

	def test_with_a_printer_app_it_still_isnt_submitted_until_printing_is_built(self):
		invoice = self.make_draft()
		get_hooks = frappe.get_hooks

		def with_printer(hook=None, *args, **kwargs):
			if hook == "fiscal_printer":
				return ["posnet_connector.receipt.print_receipt"]
			return get_hooks(hook, *args, **kwargs)

		with patch.object(frappe, "get_hooks", side_effect=with_printer):
			with self.assertRaisesRegex(frappe.ValidationError, "Polish Payments can't do yet"):
				invoice.submit()

	def test_a_companys_invoice_is_submitted(self):
		invoice = self.make_draft(tax_id="PL5260250995")
		self.assertFalse(needs_receipt(invoice))
		invoice.submit()
		self.assertEqual(invoice.docstatus, 1)

	def test_with_the_switch_off_a_consumers_invoice_is_submitted(self):
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 0)
		invoice = self.make_draft()
		invoice.submit()
		self.assertEqual(invoice.docstatus, 1)

	def test_returns_and_the_order_imports_invoices_are_left_alone(self):
		invoice = self.make_draft()
		invoice.is_return = 1
		self.assertFalse(needs_receipt(invoice))
		invoice.is_return = 0
		# conduit's Order Import makes the invoices of orders another program invoiced and printed
		frappe.flags.woocommerce_order_import = True
		try:
			self.assertFalse(needs_receipt(invoice))
		finally:
			frappe.flags.woocommerce_order_import = False
		self.assertTrue(needs_receipt(invoice))


class TestFiscalStatus(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("fiscal_status")
		self.addCleanup(frappe.db.rollback, save_point="fiscal_status")
		make_fiscal_year(today())
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 1)

	def make_draft(self, tax_id=None):
		sales_order = make_sales_order(woocommerce_id=None)
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", tax_id)
		invoice = make_sales_invoice(sales_order.name)
		invoice.insert()
		return invoice

	def test_a_consumers_draft_is_pending_while_the_switch_is_on(self):
		invoice = self.make_draft()
		self.assertEqual(invoice.fiscal_status, PENDING)
		# Turned off, it isn't any more, and is submitted needing none
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 0)
		invoice.save()
		self.assertFalse(invoice.fiscal_status)
		invoice.submit()
		self.assertEqual(invoice.fiscal_status, NOT_REQUIRED)

	def test_a_companys_invoice_is_submitted_needing_no_receipt(self):
		invoice = self.make_draft(tax_id="PL5260250995")
		self.assertFalse(invoice.fiscal_status)
		invoice.submit()
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "fiscal_status"), NOT_REQUIRED)

	def test_the_order_imports_invoice_is_submitted_needing_no_receipt(self):
		# conduit's Order Import makes and submits the invoices of orders another program invoiced and printed
		sales_order = make_sales_order(woocommerce_id=None)
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", None)
		invoice = make_sales_invoice(sales_order.name)
		frappe.flags.woocommerce_order_import = True
		try:
			invoice.insert()
			invoice.submit()
		finally:
			frappe.flags.woocommerce_order_import = False
		self.assertEqual(invoice.docstatus, 1)
		self.assertEqual(invoice.fiscal_status, NOT_REQUIRED)

	def test_a_copy_starts_without_a_receipt(self):
		invoice = self.make_draft()
		invoice.db_set({"fiscal_status": PRINTED, "fiscal_receipt_no": "123"})
		# As the form's Duplicate and an amendment copy it
		copy = frappe.copy_doc(frappe.get_doc("Sales Invoice", invoice.name), ignore_no_copy=False)
		self.assertFalse(copy.fiscal_receipt_no)
		copy.insert()
		self.assertEqual(copy.fiscal_status, PENDING)
