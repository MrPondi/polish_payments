import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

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
