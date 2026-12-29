from unittest.mock import patch

import frappe
from frappe.utils import getdate, now, today

from polish_payments.booking import book_advance_payment
from polish_payments.payment_methods import PRZELEWY24, SETTINGS
from polish_payments.tasks import check_payments, invoices
from polish_payments.tasks.invoices import check_invoiceable, enqueue_invoice, make_invoice
from polish_payments.tasks.test_check_payments import CheckCase
from polish_payments.tests.fixtures import make_import_log


class TestInvoices(CheckCase):
	def setUp(self):
		super().setUp()
		# The jobs queued after commit, which a test never reaches: it calls the job itself
		self.enqueue = patch.object(frappe, "enqueue").start()
		self.addCleanup(patch.stopall)

	def order_placed_with(self, sales_order, tax_id: str):
		"""
		The NIP the shop's order was placed with, as conduit's pull keeps it
		"""
		sales_order.db_set("woocommerce_tax_id", tax_id)

	def get_reason(self, sales_order) -> str | None:
		"""
		Why the Sales Order, as it is now, isn't invoiced
		"""
		return check_invoiceable(frappe.get_doc("Sales Order", sales_order.name))[0]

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
		self.assertEqual(self.get_reason(sales_order), "no payment of Polish Payments' pays it")
		self.assertIsNone(make_invoice(sales_order.name))

	def test_an_order_paid_in_part_is_not_invoiced(self):
		sales_order = self.add_order()
		book_advance_payment(
			sales_order, mode_of_payment=PRZELEWY24, amount=100, paid_on=today(), reference_no="PART-7001"
		)
		sales_order.reload()
		self.assertNotIn(sales_order.name, self.queued_invoices())
		self.assertEqual(self.get_reason(sales_order), "it isn't paid in full")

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

	def test_an_order_an_order_import_made_is_left_to_a_person(self):
		# Booked before the import's log listed it: whenever it was imported, the app invoices nothing
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		make_import_log(sales_order)
		self.assertIn("Order Import", self.get_reason(sales_order))
		self.assertIsNone(make_invoice(sales_order.name))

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
			self.get_reason(sales_order),
			"its buyer has no NIP, so it is invoiced once its fiscal receipt has printed",
		)

	def test_while_the_switch_is_on_a_companys_invoice_is_submitted(self):
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 1)
		sales_order = self.add_order()
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", "PL5260250995")
		self.order_placed_with(sales_order, "5260250995")
		check_payments.check_payments()
		invoice = frappe.get_doc("Sales Invoice", make_invoice(sales_order.name))
		self.assertEqual(invoice.tax_id, "PL5260250995")
		self.assertEqual(invoice.docstatus, 1)

	def test_a_private_order_on_a_companys_customer_is_left_to_a_person(self):
		sales_order = self.add_order()
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", "PL5260250995")
		self.order_placed_with(sales_order, "")
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		# The job runs on every change of the Sales Order: one comment says it
		self.assertIsNone(make_invoice(sales_order.name))
		self.assertIsNone(make_invoice(sales_order.name))
		self.assertFalse(frappe.get_all("Sales Invoice Item", filters={"sales_order": sales_order.name}))
		reason = (
			f"its order was placed with NIP none, but its Customer {sales_order.customer} has PL5260250995"
		)
		self.assertEqual(self.get_reason(sales_order), reason)
		comments = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Sales Order",
				"reference_name": sales_order.name,
				"comment_type": "Comment",
			},
			pluck="content",
		)
		self.assertEqual(len([comment for comment in comments if reason in comment]), 1, comments)

	def test_a_companys_order_on_a_customer_without_a_nip_is_left_to_a_person(self):
		sales_order = self.add_order()
		self.order_placed_with(sales_order, "PL5260250995")
		check_payments.check_payments()
		self.assertIsNone(make_invoice(sales_order.name))
		self.assertEqual(
			self.get_reason(sales_order),
			f"its order was placed with NIP PL5260250995, but its Customer {sales_order.customer} has none",
		)

	def test_the_same_nip_written_otherwise_is_the_same_buyer(self):
		sales_order = self.add_order()
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", "5260250995")
		self.order_placed_with(sales_order, "PL 526-025-09-95")
		check_payments.check_payments()
		self.assertTrue(make_invoice(sales_order.name))

	def test_a_private_order_on_a_private_customer_is_invoiced(self):
		sales_order = self.add_order()
		self.order_placed_with(sales_order, "")
		check_payments.check_payments()
		self.assertTrue(make_invoice(sales_order.name))

	def flag(self, sales_order: str, message: str, *, finance: bool) -> None:
		"""
		A flag of conduit's on the Sales Order, one that may make its invoice wrong or not
		"""
		values = {"woocommerce_sync_issue": message, "woocommerce_finance_issue": int(finance)}
		frappe.db.set_value("Sales Order", sales_order, values)

	def test_a_finance_flag_holds_the_invoice_until_a_person_marks_it_dealt_with(self):
		sales_order = self.add_order()
		self.order_placed_with(sales_order, "")
		self.flag(
			sales_order.name,
			"Placed as Jan Kowalski, but its Customer is Anna Nowak: check who bought it before invoicing",
			finance=True,
		)
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertIsNone(make_invoice(sales_order.name))
		self.assertEqual(
			self.get_reason(sales_order),
			"it has a WooCommerce sync issue that may make its invoice wrong, not yet marked dealt with",
		)

		# conduit's mark_sync_issue_checked writes it with db_set, which queues the job again
		self.enqueue.reset_mock()
		values = {
			"woocommerce_sync_issue_checked_by": "Administrator",
			"woocommerce_sync_issue_checked_on": now(),
			"woocommerce_finance_issue": 0,
		}
		frappe.get_doc("Sales Order", sales_order.name).db_set(values)
		self.assertIn(sales_order.name, self.queued_invoices())
		self.assertTrue(make_invoice(sales_order.name))

	def test_a_flag_that_doesnt_touch_the_invoice_doesnt_hold_it(self):
		sales_order = self.add_order()
		self.order_placed_with(sales_order, "")
		self.flag(sales_order.name, "The courier can't be given the phone number +48 000", finance=False)
		# Its payment queues the job, and nobody marks the flag
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertIn(sales_order.name, self.queued_invoices())
		self.assertIsNone(self.get_reason(sales_order))
		self.assertTrue(make_invoice(sales_order.name))

	def test_only_an_open_finance_flag_holds_the_invoice(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		for finance, checked_on, held in ((0, None, False), (1, None, True), (1, now(), False)):
			with self.subTest(finance=finance, checked_on=checked_on):
				values = {
					"woocommerce_sync_issue": "A flag",
					"woocommerce_finance_issue": finance,
					"woocommerce_sync_issue_checked_on": checked_on,
				}
				frappe.db.set_value("Sales Order", sales_order.name, values)
				self.assertEqual("sync issue" in (self.get_reason(sales_order) or ""), held)

	def test_the_buyer_is_compared_once_per_attempt(self):
		sales_order = self.add_order()
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", "PL5260250995")
		self.order_placed_with(sales_order, "")
		check_payments.check_payments()
		with patch.object(invoices, "get_buyer_mismatch", wraps=invoices.get_buyer_mismatch) as compared:
			self.assertIsNone(make_invoice(sales_order.name))
		compared.assert_called_once()

	def test_a_job_whose_sales_order_is_gone_or_cancelled_does_nothing(self):
		cancelled = self.add_order()
		cancelled.cancel()
		for name in ("SAL-ORD-NOT-THERE", cancelled.name):
			with self.subTest(name=name):
				self.assertIsNone(make_invoice(name))
		frappe.log_error.assert_not_called()
		self.assertFalse(
			frappe.get_all(
				"Comment",
				filters={
					"reference_doctype": "Sales Order",
					"reference_name": cancelled.name,
					"comment_type": "Comment",
				},
			)
		)


class TestFailedAttemptsQueueNothing(CheckCase):
	"""
	Rolling back to a savepoint undoes the writes, not what was queued for the commit: an attempt that fails
	must leave no job behind, which would run once the job commits, about a document that doesn't exist (a
	Sales Invoice whose number the next one takes)
	"""

	def setUp(self):
		super().setUp()
		# A job queued after commit is kept as a marker in the commit's callbacks, as Frappe queues it there
		self.patch(frappe, "enqueue", side_effect=self.enqueue)

	@staticmethod
	def enqueue(method, enqueue_after_commit=False, **kwargs):
		def job():
			pass

		job.queued = (method, kwargs.get("sales_order") or kwargs.get("invoice"))
		frappe.db.after_commit.add(job)

	@staticmethod
	def queued_jobs() -> list:
		return [
			function.queued for function in frappe.db.after_commit._functions if hasattr(function, "queued")
		]

	def test_a_failed_invoice_leaves_no_job_queued_by_its_submit(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		before = self.queued_jobs()
		submitted = []
		create_invoice = invoices.create_invoice

		def submit_then_fail(doc):
			# The invoice is submitted, and its on_submit queues its sending (as ksef_bridge's would), then
			# something after it fails
			invoice = create_invoice(doc)
			submitted.append(invoice.name)
			frappe.enqueue(
				"ksef_bridge.send_invoice", queue="long", enqueue_after_commit=True, invoice=invoice.name
			)
			raise frappe.ValidationError("Something after the submit")

		with patch.object(invoices, "create_invoice", side_effect=submit_then_fail):
			self.assertIsNone(make_invoice(sales_order.name))
		self.assertTrue(submitted)
		self.assertFalse(frappe.db.exists("Sales Invoice", submitted[0]))
		self.assertEqual(self.queued_jobs(), before)
		# What was queued before the attempt stays queued
		self.assertIn(("polish_payments.tasks.invoices.make_invoice", sales_order.name), before)

		# The next attempt makes it, under the number the failed one would have had
		self.assertEqual(make_invoice(sales_order.name), submitted[0])

	def test_a_failed_booking_leaves_no_invoice_job_queued(self):
		sales_order = self.add_order()
		book_advance_payment = check_payments.book_advance_payment

		def book_then_fail(*args, **kwargs):
			# Submitting the Payment Entry writes the Sales Order's advance_paid, whose on_change queues its invoice
			book_advance_payment(*args, **kwargs)
			raise frappe.ValidationError("Something after the submit")

		with patch.object(check_payments, "book_advance_payment", side_effect=book_then_fail):
			check_payments.check_payments()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")
		self.assertFalse(self.get_payment_entries(sales_order.name))
		self.assertNotIn(
			("polish_payments.tasks.invoices.make_invoice", sales_order.name), self.queued_jobs()
		)

		# Booked for good, it queues the invoice
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertIn(("polish_payments.tasks.invoices.make_invoice", sales_order.name), self.queued_jobs())
