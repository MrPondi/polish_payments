import json
import logging
from unittest.mock import MagicMock, patch

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

from polish_payments import live
from polish_payments.booking import ImportedOrders, is_imported
from polish_payments.install import set_up
from polish_payments.live import read_setting
from polish_payments.patches import close_confirmations_of_cancelled_orders
from polish_payments.payment_methods import GATEWAY_ID_FIELD, PRZELEWY24, SETTINGS, has_stored_gateways
from polish_payments.polish_payments.doctype.payment_confirmation.payment_confirmation import (
	mark_issue_checked,
)
from polish_payments.processors import get_processor
from polish_payments.przelewy24 import check as przelewy24
from polish_payments.przelewy24.client import Przelewy24AnswerError, Przelewy24Error, Przelewy24Unavailable
from polish_payments.tasks import check_payments, invoices, sweep
from polish_payments.tasks.check_payments import check_payment, check_payments_now
from polish_payments.tests.fixtures import (
	ABBR,
	COMPANY,
	SERVER,
	make_fiscal_year,
	make_import_log,
	make_sales_order,
	make_server,
	set_integrations_live,
)

PAID_ON = add_days(today(), -1)
ORDER_DATE = add_days(today(), -2)


def make_wc_order(total="1234.50", payment_method="przelewy24", session_id="7001_abc"):
	return _dict(
		{
			"payment_method": payment_method,
			"total": total,
			"currency": "PLN",
			"meta_data": json.dumps([{"id": 1, "key": "_p24_order_session_id", "value": session_id}]),
		}
	)


def make_transaction(**values):
	return {
		"orderId": 316000123,
		"sessionId": "7001_abc",
		"status": 2,
		"amount": 123450,
		"currency": "PLN",
		"dateOfTransaction": getdate(PAID_ON).strftime("%Y%m%d") + "1000",
		**values,
	}


class CheckCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The company and its shop, which the class rolls back once done
		make_server()
		make_fiscal_year(ORDER_DATE)
		make_fiscal_year(PAID_ON)
		set_up()

	def setUp(self):
		# Each test starts from the class's documents and adds its own, rolled back after it
		frappe.db.savepoint("check_payments_test")
		self.addCleanup(frappe.db.rollback, save_point="check_payments_test")
		settings = frappe.get_doc(SETTINGS)
		settings.payment_method_map = []
		settings.append(
			"payment_method_map",
			{"woocommerce_server": SERVER, "payment_method": "przelewy24", "mode_of_payment": PRZELEWY24},
		)
		settings.append("payment_method_map", {"woocommerce_server": SERVER, "payment_method": "bacs"})
		settings.save()
		frappe.db.set_single_value("Przelewy24 Settings", "enabled", 1)
		# A site that may call Przelewy24, which the tests mock
		set_integrations_live(self)

		# The shop's orders and Przelewy24's transactions, by id
		self.wc_orders = {}
		self.transactions = {}
		self.client = MagicMock()
		self.client.get_transaction_by_session_id.side_effect = lambda session_id, **kwargs: (
			self.transactions.get(session_id)
		)
		self.patch(przelewy24, "get_client", return_value=self.client)
		self.patch(
			check_payments,
			"load_orders",
			side_effect=lambda server, ids, meta_keys: {
				str(i): self.wc_orders[str(i)] for i in ids if str(i) in self.wc_orders
			},
		)
		# A test's documents are rolled back after it, not committed, and its errors aren't logged: Error Logs
		# outlive a rollback
		self.patch(check_payments, "commit")
		self.patch(check_payments, "rollback")
		self.patch(invoices, "commit")
		self.patch(frappe, "log_error")

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		patcher.start()
		self.addCleanup(patcher.stop)

	def add_order(self, woocommerce_id=7001, transaction=None, wc_order=None, **values):
		sales_order = make_sales_order(woocommerce_id=woocommerce_id, transaction_date=ORDER_DATE, **values)
		session_id = f"{woocommerce_id}_abc"
		self.wc_orders[str(woocommerce_id)] = wc_order or make_wc_order(session_id=session_id)
		self.transactions[session_id] = (
			make_transaction(sessionId=session_id, **transaction)
			if transaction is not None
			else make_transaction(sessionId=session_id)
		)
		return sales_order

	def get_payment_entries(self, sales_order) -> list:
		return frappe.get_all(
			"Payment Entry",
			filters=[["Payment Entry Reference", "reference_name", "=", sales_order], ["docstatus", "<", 2]],
			pluck="name",
		)

	def assert_booked(self, sales_order):
		"""
		That the Sales Order's payment was booked, saying why not when it wasn't
		"""
		confirmation = self.get_confirmation(sales_order)
		self.assertIsNotNone(confirmation, "No Payment Confirmation was made")
		self.assertEqual(confirmation.status, "Booked", confirmation.message)

	def get_confirmation(self, sales_order):
		names = frappe.get_all("Payment Confirmation", filters={"sales_order": sales_order}, pluck="name")
		self.assertLessEqual(len(names), 1)
		return frappe.get_doc("Payment Confirmation", names[0]) if names else None


class TestBooking(CheckCase):
	def test_a_paid_order_is_booked_as_an_advance_on_the_clearing_account(self):
		sales_order = self.add_order()
		check_payments.check_payments()

		self.assert_booked(sales_order.name)
		[name] = self.get_payment_entries(sales_order.name)
		payment = frappe.get_doc("Payment Entry", name)
		self.assertEqual(payment.docstatus, 1)
		self.assertEqual(payment.payment_type, "Receive")
		self.assertEqual(payment.party, sales_order.customer)
		self.assertEqual(payment.paid_to, f"Przelewy24 - {ABBR}")
		self.assertEqual(payment.mode_of_payment, PRZELEWY24)
		self.assertEqual(payment.reference_no, "316000123")
		self.assertEqual(getdate(payment.posting_date), getdate(PAID_ON))
		self.assertEqual(getdate(payment.reference_date), getdate(PAID_ON))
		self.assertEqual(payment.paid_amount, 1234.5)
		self.assertFalse(payment.bank_account)
		self.assertEqual(
			[(row.reference_doctype, row.reference_name, row.allocated_amount) for row in payment.references],
			[("Sales Order", sales_order.name, 1234.5)],
		)
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "advance_paid"), 1234.5)

		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(
			(confirmation.status, confirmation.external_id, confirmation.payment_entry, confirmation.amount),
			("Booked", "316000123", name, 1234.5),
		)
		self.assertEqual(confirmation.processor, "Przelewy24")
		self.assertEqual(confirmation.woocommerce_id, "7001")

	def test_the_confirmation_keeps_what_przelewy24_kept_of_the_payment(self):
		sales_order = self.add_order(transaction={"fee": "1755"})
		check_payments.check_payments()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(
			(confirmation.status, confirmation.amount, confirmation.fee), ("Booked", 1234.5, 17.55)
		)

	def test_running_again_books_nothing_more(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		check_payments.check_payments()
		self.assertEqual(len(self.get_payment_entries(sales_order.name)), 1)
		self.assertEqual(self.client.get_transaction_by_session_id.call_count, 1)

	def test_a_sales_order_on_hold_is_booked(self):
		sales_order = self.add_order()
		sales_order.update_status("Hold")
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertEqual(len(self.get_payment_entries(sales_order.name)), 1)

	def test_a_transaction_the_registry_has_is_not_booked_again(self):
		other = self.add_order(woocommerce_id=7002)
		check_payments.check_payments()
		# The same Przelewy24 transaction, said to pay another order
		sales_order = self.add_order(woocommerce_id=7003)
		check_payments.check_payments()
		self.assertEqual(len(self.get_payment_entries(other.name)), 1)
		self.assertEqual(self.get_payment_entries(sales_order.name), [])
		self.assertEqual(self.get_confirmation(other.name).status, "Booked")
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.external_id), ("Needs Review", None))
		self.assertIn("doesn't pay this Sales Order", confirmation.message)

	def test_a_payment_entry_made_by_hand_with_the_id_is_respected(self):
		sales_order = self.add_order()
		frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"name": "MANUAL-P24",
				"docstatus": 1,
				"reference_no": "316 000 123",
			}
		).db_insert()
		check_payments.check_payments()
		self.assertEqual(self.get_payment_entries(sales_order.name), [])
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")

	def test_a_cancelled_payment_frees_its_id_and_the_next_run_books_it_again(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		[first] = self.get_payment_entries(sales_order.name)
		frappe.get_doc("Payment Entry", first).cancel()
		check_payments.check_payments()
		[second] = self.get_payment_entries(sales_order.name)
		self.assertNotEqual(first, second)
		self.assertEqual(self.get_confirmation(sales_order.name).payment_entry, second)

	def test_a_waiting_order_is_booked_once_paid_on_the_same_confirmation(self):
		sales_order = self.add_order(transaction={"status": 0, "orderId": 0, "dateOfTransaction": None})
		check_payments.check_payments()
		self.assertEqual(self.get_payment_entries(sales_order.name), [])
		waiting = self.get_confirmation(sales_order.name)
		self.assertEqual((waiting.status, waiting.external_id), ("Waiting", None))

		self.transactions["7001_abc"] = make_transaction()
		check_payments.check_payments()
		booked = self.get_confirmation(sales_order.name)
		self.assertEqual(
			(booked.name, booked.status, booked.external_id), (waiting.name, "Booked", "316000123")
		)

	def test_an_unchanged_answer_only_marks_when_it_was_asked(self):
		sales_order = self.add_order(transaction={"status": 0, "orderId": 0, "dateOfTransaction": None})
		check_payments.check_payments()
		confirmation = self.get_confirmation(sales_order.name)
		frappe.db.set_value(
			"Payment Confirmation", confirmation.name, "last_checked", "2026-01-01", update_modified=False
		)
		check_payments.check_payments()
		after = self.get_confirmation(sales_order.name)
		self.assertEqual(after.modified, confirmation.modified)
		self.assertGreater(str(after.last_checked), "2026-01-01")

	def test_an_amount_the_sales_order_does_not_owe_needs_review(self):
		# The shop's total is the processor's, but the Sales Order's differs, which conduit flags
		sales_order = self.add_order(rate=1000)
		check_payments.check_payments()
		self.assertEqual(self.get_payment_entries(sales_order.name), [])
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.amount), ("Needs Review", 1234.5))

	def test_an_order_erpnext_rounded_needs_review_and_says_why(self):
		# Rounded to the złoty, 1234.50 is 1234 (half to even): the Sales Order owes less than was paid
		sales_order = self.add_order(disable_rounded_total=0)
		self.assertEqual(sales_order.rounded_total, 1234)
		check_payments.check_payments()
		self.assertFalse(self.get_payment_entries(sales_order.name))
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Needs Review")
		self.assertIn("Disable Rounded Total", confirmation.message)

	def test_a_mode_of_payment_without_an_account_for_the_company_needs_review(self):
		frappe.db.delete("Mode of Payment Account", {"parent": PRZELEWY24, "company": COMPANY})
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assertEqual(self.get_payment_entries(sales_order.name), [])
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Needs Review")
		self.assertIn("has no account for company", confirmation.message)


class TestPickingOrders(CheckCase):
	def test_only_unpaid_open_orders_of_an_enabled_processor_within_the_lookback_are_asked(self):
		asked = self.add_order(woocommerce_id=7001)
		self.add_order(woocommerce_id=7002, wc_order=make_wc_order(payment_method="bacs"))
		self.add_order(woocommerce_id=7003, wc_order=make_wc_order(payment_method="cod"))
		closed = self.add_order(woocommerce_id=7004)
		closed.update_status("Closed")
		paid = self.add_order(woocommerce_id=7005)
		draft = frappe.new_doc("Payment Entry")
		draft.update({"name": "DRAFT-PAYMENT", "docstatus": 0})
		draft.append("references", {"reference_doctype": "Sales Order", "reference_name": paid.name})
		draft.db_insert()
		for row in draft.references:
			row.db_insert()
		old = make_sales_order(woocommerce_id=7006, transaction_date=add_days(today(), -90))
		self.wc_orders["7006"] = make_wc_order(session_id="7006_abc")
		self.add_order(woocommerce_id=7007, wc_order=None)
		del self.wc_orders["7007"]

		check_payments.check_payments()
		self.client.get_transaction_by_session_id.assert_called_once_with(
			"7001_abc", reference_name=asked.name
		)
		self.assertFalse(self.get_confirmation(old.name))

	def test_an_order_whose_stored_gateway_is_no_processors_is_not_read_from_the_shop(self):
		if not has_stored_gateways():
			self.skipTest("this conduit keeps no gateway id on the Sales Order")
		asked = self.add_order(woocommerce_id=7001)
		asked.db_set(GATEWAY_ID_FIELD, "przelewy24")
		transfer = self.add_order(woocommerce_id=7002, wc_order=make_wc_order(payment_method="bacs"))
		transfer.db_set(GATEWAY_ID_FIELD, "bacs")
		read = []
		load_orders = check_payments.load_orders

		def record(server, ids, meta_keys):
			read.extend(str(i) for i in ids)
			return load_orders(server, ids, meta_keys)

		with patch.object(check_payments, "load_orders", side_effect=record):
			check_payments.check_payments()
		self.assertEqual(read, ["7001"])
		self.assert_booked(asked.name)

	def test_an_order_an_order_import_made_is_left_to_a_person(self):
		imported = self.add_order(woocommerce_id=7001)
		make_import_log(imported)
		asked = self.add_order(woocommerce_id=7002)
		check_payments.check_payments()
		self.client.get_transaction_by_session_id.assert_called_once_with(
			"7002_abc", reference_name=asked.name
		)
		self.assertIsNone(self.get_confirmation(imported.name))
		self.assertRaisesRegex(frappe.ValidationError, "Order Import", check_payment, imported.name)

	def test_a_disabled_processor_is_not_asked(self):
		self.add_order()
		frappe.db.set_single_value("Przelewy24 Settings", "enabled", 0)
		check_payments.check_payments()
		self.client.get_transaction_by_session_id.assert_not_called()


class TestFailures(CheckCase):
	"""
	One order Przelewy24 fails to answer about never stops the others; refused credentials and an outage do
	"""

	def answer_with(self, errors: dict):
		"""
		Przelewy24 raises the error given for a session, and answers the others
		"""

		def answer(session_id, **kwargs):
			if error := errors.get(session_id):
				raise error
			return self.transactions.get(session_id)

		self.client.get_transaction_by_session_id.side_effect = answer

	def test_refused_credentials_stop_the_run(self):
		for woocommerce_id, refusal in ((7001, "401: Incorrect authentication"), (7003, "403: Forbidden")):
			with self.subTest(refusal=refusal):
				frappe.log_error.reset_mock()
				self.client.reset_mock()
				self.add_order(woocommerce_id=woocommerce_id)
				self.add_order(woocommerce_id=woocommerce_id + 1)
				self.client.get_transaction_by_session_id.side_effect = Przelewy24Unavailable(refusal)
				check_payments.check_payments()
				self.assertEqual(self.client.get_transaction_by_session_id.call_count, 1)
				self.assertFalse(frappe.get_all("Payment Confirmation", pluck="name"))
				frappe.log_error.assert_called_once()

	def test_an_order_przelewy24_could_not_be_asked_about_is_left_for_the_next_run(self):
		first = self.add_order(woocommerce_id=7001)
		second = self.add_order(woocommerce_id=7002, transaction={"orderId": 316000124})
		self.answer_with({"7001_abc": Przelewy24Error("503: busy")})
		check_payments.check_payments()
		self.assertFalse(self.get_confirmation(first.name))
		self.assert_booked(second.name)
		frappe.log_error.assert_called_once()

		self.answer_with({})
		check_payments.check_payments()
		self.assert_booked(first.name)

	def test_an_outage_stops_the_run_after_several_orders_in_a_row(self):
		for woocommerce_id in range(7001, 7006):
			self.add_order(woocommerce_id=woocommerce_id)
		self.client.get_transaction_by_session_id.side_effect = Przelewy24Error("couldn't be reached")
		check_payments.check_payments()
		self.assertEqual(
			self.client.get_transaction_by_session_id.call_count, check_payments.MAX_FAILED_IN_A_ROW
		)

	def test_an_answer_between_failures_counts_them_again(self):
		orders = [self.add_order(woocommerce_id=woocommerce_id) for woocommerce_id in range(7001, 7006)]
		down = Przelewy24Error("couldn't be reached")
		self.answer_with({"7001_abc": down, "7002_abc": down, "7004_abc": down, "7005_abc": down})
		check_payments.check_payments()
		self.assertEqual(self.client.get_transaction_by_session_id.call_count, 5)
		self.assert_booked(orders[2].name)

	def test_odd_answers_alone_stop_the_run_and_park_nothing(self):
		# Not JSON, as a proxy's error page: Przelewy24 answered no order as its API says, so the fault may be its
		for woocommerce_id in range(7001, 7006):
			self.add_order(woocommerce_id=woocommerce_id)
		self.client.get_transaction_by_session_id.side_effect = Przelewy24AnswerError(
			"Przelewy24 answered as its API doesn't say: <html>"
		)
		check_payments.check_payments()
		# They count as failures in a row, and stop it
		self.assertEqual(
			self.client.get_transaction_by_session_id.call_count, check_payments.MAX_FAILED_IN_A_ROW
		)
		self.assertFalse(frappe.get_all("Payment Confirmation", pluck="name"))
		self.assertEqual(frappe.log_error.call_count, check_payments.MAX_FAILED_IN_A_ROW)

	def test_an_odd_answer_does_not_count_the_failures_again(self):
		orders = [self.add_order(woocommerce_id=woocommerce_id) for woocommerce_id in range(7001, 7006)]
		odd = Przelewy24AnswerError("Przelewy24 answered 400: Invalid sessionId")
		down = Przelewy24Error("couldn't be reached")
		self.answer_with({"7001_abc": down, "7002_abc": odd, "7003_abc": down})
		check_payments.check_payments()
		self.assertEqual(self.client.get_transaction_by_session_id.call_count, 3)
		self.assertFalse(self.get_confirmation(orders[3].name))

	def test_an_odd_answer_with_no_other_answer_is_only_logged_and_asked_again(self):
		first = self.add_order(woocommerce_id=7001)
		second = self.add_order(woocommerce_id=7002)
		odd = Przelewy24AnswerError("Przelewy24 answered 400: Invalid sessionId")
		self.answer_with({"7001_abc": odd, "7002_abc": odd})
		check_payments.check_payments()
		self.assertFalse(self.get_confirmation(first.name))
		self.assertFalse(self.get_confirmation(second.name))
		self.assertEqual(frappe.log_error.call_count, 2)

		self.client.reset_mock()
		check_payments.check_payments()
		self.assertEqual(self.client.get_transaction_by_session_id.call_count, 2)

	def test_an_order_przelewy24_refuses_to_answer_about_needs_review_until_a_person_says(self):
		refused = self.add_order(woocommerce_id=7001)
		other = self.add_order(woocommerce_id=7002, transaction={"orderId": 316000124})
		self.answer_with({"7001_abc": Przelewy24AnswerError("Przelewy24 answered 400: Invalid sessionId")})
		check_payments.check_payments()
		# Przelewy24 answered another order, after this one: the fault is this order's
		self.assert_booked(other.name)
		confirmation = self.get_confirmation(refused.name)
		self.assertEqual((confirmation.status, confirmation.issue), ("Needs Review", "Request Failed"))
		self.assertIn("Invalid sessionId", confirmation.message)
		self.assertIn("Invalid sessionId", confirmation.issue_message)
		frappe.log_error.assert_called_once()

		# Not asked again, hour after hour
		self.client.reset_mock()
		check_payments.check_payments()
		self.client.get_transaction_by_session_id.assert_not_called()

		# A person marks it dealt with: it is asked again, and a new failure puts it back, as Przelewy24
		# answered another order in the run
		mark_issue_checked(confirmation.name)
		self.add_order(woocommerce_id=7003, transaction={"orderId": 316000125, "status": 0})
		check_payments.check_payments()
		self.assertEqual(self.client.get_transaction_by_session_id.call_count, 2)
		confirmation.reload()
		self.assertEqual(confirmation.issue, "Request Failed")
		self.assertIsNone(confirmation.issue_checked_on)

		# Answered at last, it is booked and the issue goes
		mark_issue_checked(confirmation.name)
		self.answer_with({})
		check_payments.check_payments()
		self.assert_booked(refused.name)
		confirmation.reload()
		self.assertFalse(confirmation.issue)

	def test_a_parked_order_whose_transaction_was_known_is_unparked_by_an_answer(self):
		waiting = self.add_order(woocommerce_id=7001, transaction={"status": 0})
		check_payments.check_payments()
		confirmation = self.get_confirmation(waiting.name)
		self.assertEqual((confirmation.status, confirmation.external_id), ("Waiting", "316000123"))

		# Parked on that confirmation, the one with the transaction's id, not on another without it
		self.add_order(woocommerce_id=7002, transaction={"orderId": 316000124, "status": 0})
		self.answer_with({"7001_abc": Przelewy24AnswerError("Przelewy24 answered 400: Invalid sessionId")})
		check_payments.check_payments()
		confirmation.reload()
		self.assertEqual((confirmation.status, confirmation.issue), ("Needs Review", "Request Failed"))
		self.assertEqual(self.get_confirmation(waiting.name).name, confirmation.name)

		# Marked dealt with and answered, it is booked on it, and is no longer parked
		mark_issue_checked(confirmation.name)
		self.transactions["7001_abc"]["status"] = 2
		self.answer_with({})
		check_payments.check_payments()
		self.assert_booked(waiting.name)
		self.assertFalse(check_payments.get_orders_not_asked())

	def test_an_answer_unparks_every_confirmation_of_the_order(self):
		sales_order = self.add_order(woocommerce_id=7001, transaction={"status": 0})
		check_payments.check_payments()
		answered = self.get_confirmation(sales_order.name)
		# One parked before the transaction's id was known, without it
		processor = get_processor("Przelewy24")
		parked = check_payments.record_confirmation(
			sales_order,
			processor,
			check_payments.get_request_failed_result(Przelewy24AnswerError("400: Invalid sessionId")),
			None,
		)
		self.assertNotEqual(parked.name, answered.name)
		self.assertEqual(check_payments.get_orders_not_asked(), {sales_order.name})

		# The Check Payments button asks it all the same, and the answer, kept on the other, unparks it
		self.transactions["7001_abc"]["status"] = 2
		result = check_payment(sales_order.name)
		self.assertEqual((result["name"], result["status"]), (answered.name, "Booked"))
		parked.reload()
		self.assertFalse(parked.issue)
		self.assertFalse(check_payments.get_orders_not_asked())


class TestCancelledOrder(CheckCase):
	"""
	A Sales Order cancelled (the shop's order was, or a person amends it) closes what still waits on it
	"""

	def test_its_waiting_confirmation_is_closed_and_not_asked_about_again(self):
		sales_order = self.add_order(transaction={"status": 0, "orderId": 0, "dateOfTransaction": None})
		check_payments.check_payments()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Waiting")

		sales_order.cancel()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(
			(confirmation.status, confirmation.message, confirmation.processor_status),
			("Order Cancelled", "Sales Order cancelled", "0 no payment"),
		)
		self.client.reset_mock()
		check_payments.check_payments()
		self.client.get_transaction_by_session_id.assert_not_called()

	def test_a_parked_confirmation_is_closed_and_leaves_the_review_lists(self):
		parked = self.add_order(woocommerce_id=7001)
		self.add_order(woocommerce_id=7002, transaction={"orderId": 316000124})

		def answer(session_id, **kwargs):
			# Przelewy24 refuses to answer about this order, and answers the other
			if session_id == "7001_abc":
				raise Przelewy24AnswerError("Przelewy24 answered 400: Invalid sessionId")
			return self.transactions.get(session_id)

		self.client.get_transaction_by_session_id.side_effect = answer
		check_payments.check_payments()
		confirmation = self.get_confirmation(parked.name)
		self.assertEqual((confirmation.status, confirmation.issue), ("Needs Review", "Request Failed"))
		self.assertTrue(is_counted("Payments to Review", confirmation.name))
		self.assertIn(confirmation.name, sweep.get_state("needs_review")["names"])

		parked.cancel()
		confirmation.reload()
		self.assertEqual(confirmation.status, "Order Cancelled")
		self.assertFalse(confirmation.issue or confirmation.issue_message)
		# What Przelewy24 said stays
		self.assertEqual(confirmation.processor_status, "request failed")
		self.assertNotIn(confirmation.name, sweep.get_state("needs_review")["names"])
		self.assertFalse(is_counted("Payments to Review", confirmation.name))

	def test_what_the_processor_refused_stays(self):
		sales_order = self.add_order()
		refused = frappe.get_doc(
			{
				"doctype": "Payment Confirmation",
				"sales_order": sales_order.name,
				"processor": PRZELEWY24,
				"status": "Refused",
			}
		).insert(ignore_permissions=True)
		sales_order.cancel()
		refused.reload()
		self.assertEqual(refused.status, "Refused")

	def test_its_amendment_takes_the_confirmation_of_the_same_transaction_over(self):
		# The Sales Order's total isn't what was paid: Needs Review, with Przelewy24's transaction
		sales_order = self.add_order(rate=1000)
		check_payments.check_payments()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.external_id), ("Needs Review", "316000123"))

		# A person cancels it and makes its amendment, at the shop's total
		sales_order.cancel()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Order Cancelled")
		amendment = make_sales_order(woocommerce_id=7001, transaction_date=ORDER_DATE)
		check_payments.check_payments()
		self.assert_booked(amendment.name)
		self.assertEqual(self.get_confirmation(amendment.name).name, confirmation.name)
		self.assertIsNone(self.get_confirmation(sales_order.name))

	def test_the_patch_closes_those_cancelled_before(self):
		sales_order = self.add_order(transaction={"status": 0, "orderId": 0, "dateOfTransaction": None})
		check_payments.check_payments()
		sales_order.cancel()
		# As one cancelled before its cancel closed it
		confirmation = self.get_confirmation(sales_order.name)
		frappe.db.set_value("Payment Confirmation", confirmation.name, "status", "Needs Review")
		open_order = self.add_order(
			woocommerce_id=7002, transaction={"status": 0, "orderId": 0, "dateOfTransaction": None}
		)
		check_payments.check_payments()

		close_confirmations_of_cancelled_orders.execute()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Order Cancelled")
		self.assertEqual(self.get_confirmation(open_order.name).status, "Waiting")


def is_counted(card: str, confirmation: str) -> bool:
	"""
	Whether a Number Card of Payment Confirmations counts the one given: a Custom one by the list it opens, a
	Document Type one by its filters
	"""
	card = frappe.get_doc("Number Card", card)
	if card.type == "Custom":
		route_options = frappe.get_attr(card.method)()["route_options"]
		filters = [["Payment Confirmation", field, *value] for field, value in route_options.items()]
	else:
		filters = json.loads(card.filters_json)
	return bool(frappe.get_all("Payment Confirmation", filters=[*filters, ["name", "=", confirmation]]))


class TestImported(CheckCase):
	"""
	A Sales Order a WooCommerce Order Import made is known by the import's log, which stays after the import
	"""

	def test_its_own_sales_order_and_the_others_of_its_order_are_imported(self):
		imported = make_sales_order(woocommerce_id=7001, transaction_date=ORDER_DATE)
		other = make_sales_order(woocommerce_id=7002, transaction_date=ORDER_DATE)
		self.assertFalse(is_imported(imported.name))
		make_import_log(imported, result="Paid")
		self.assertTrue(is_imported(imported.name))
		self.assertFalse(is_imported(other.name))
		# Its amendment, made once it is cancelled, is another Sales Order of the same WooCommerce order
		imported.cancel()
		amendment = make_sales_order(woocommerce_id=7001, transaction_date=ORDER_DATE)
		self.assertTrue(is_imported(amendment.name))
		# The same, read once for a run
		read_once = ImportedOrders()
		for sales_order, expected in ((imported, True), (other, False), (amendment, True)):
			self.assertEqual(
				read_once.has(sales_order.name, sales_order.woocommerce_server, sales_order.woocommerce_id),
				expected,
			)

	def test_an_order_the_import_skipped_or_failed_is_not(self):
		sales_order = make_sales_order(woocommerce_id=7001, transaction_date=ORDER_DATE)
		for result in ("Skipped", "Failed"):
			make_import_log(sales_order, result=result)
		self.assertFalse(is_imported(sales_order.name))
		self.assertFalse(
			ImportedOrders().has(sales_order.name, sales_order.woocommerce_server, sales_order.woocommerce_id)
		)


class TestCheckOneOrder(CheckCase):
	def test_it_books_the_sales_order_now_whatever_its_date(self):
		sales_order = self.add_order()
		frappe.db.set_single_value(SETTINGS, "lookback_days", 1)
		result = check_payment(sales_order.name)
		self.assertEqual(result["status"], "Booked", result["message"])
		self.assertEqual(result["payment_entry"], self.get_payment_entries(sales_order.name)[0])

	def test_an_order_of_no_processor_is_refused(self):
		sales_order = self.add_order(wc_order=make_wc_order(payment_method="bacs"))
		self.assertRaises(frappe.ValidationError, check_payment, sales_order.name)

	def test_a_paid_order_is_refused(self):
		sales_order = self.add_order()
		check_payment(sales_order.name)
		self.assertRaises(frappe.ValidationError, check_payment, sales_order.name)

	def test_a_processor_that_can_not_be_asked_says_so(self):
		sales_order = self.add_order()
		self.client.get_transaction_by_session_id.side_effect = Przelewy24Unavailable("401")
		self.assertRaisesRegex(frappe.ValidationError, "401", check_payment, sales_order.name)

	def test_an_order_przelewy24_refuses_to_answer_about_says_so(self):
		sales_order = self.add_order()
		self.client.get_transaction_by_session_id.side_effect = Przelewy24AnswerError("400: bad")
		self.assertRaisesRegex(frappe.ValidationError, "400: bad", check_payment, sales_order.name)
		self.assertFalse(self.get_confirmation(sales_order.name))


class TestCheckPaymentsNow(CheckCase):
	def setUp(self):
		super().setUp()
		self.enqueue = MagicMock()
		self.patch(check_payments.frappe, "enqueue", new=self.enqueue)
		self.patch(check_payments, "is_job_enqueued", return_value=False)

	def test_queues_the_hours_check_of_the_processor(self):
		self.assertTrue(check_payments_now(PRZELEWY24))
		self.enqueue.assert_called_once()
		args, kwargs = self.enqueue.call_args
		self.assertEqual(args, ("polish_payments.tasks.check_payments.check_payments",))
		self.assertEqual(kwargs["processor"], PRZELEWY24)
		self.assertEqual(kwargs["queue"], "long")
		self.assertEqual(kwargs["job_id"], "polish_payments_check_payments::Przelewy24")

	def test_not_again_while_one_is_queued(self):
		check_payments.is_job_enqueued.return_value = True
		self.assertFalse(check_payments_now(PRZELEWY24))
		self.enqueue.assert_not_called()

	def test_a_disabled_processor_is_refused(self):
		frappe.db.set_single_value("Przelewy24 Settings", "enabled", 0)
		self.assertRaises(frappe.ValidationError, check_payments_now, PRZELEWY24)
		self.enqueue.assert_not_called()

	def test_the_run_asks_only_the_processor_named(self):
		sales_order = self.add_order()
		check_payments.check_payments(processor="Credit Agricole")
		self.client.get_transaction_by_session_id.assert_not_called()
		check_payments.check_payments(processor=PRZELEWY24)
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Booked")


class TestIntegrationsOff(CheckCase):
	"""
	A restored or copied site, whose config doesn't turn integrations_live on, asks Przelewy24 nothing
	"""

	def setUp(self):
		super().setUp()
		set_integrations_live(self, False)

	def test_the_hourly_check_skips_quietly(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.client.get_transaction_by_session_id.assert_not_called()
		check_payments.load_orders.assert_not_called()
		self.assertIsNone(self.get_confirmation(sales_order.name))
		frappe.log_error.assert_not_called()

	def test_the_buttons_say_why(self):
		sales_order = self.add_order()
		self.patch(check_payments.frappe, "enqueue")
		for call in (lambda: check_payment(sales_order.name), lambda: check_payments_now(PRZELEWY24)):
			with self.subTest(call=call):
				self.assertRaisesRegex(frappe.ValidationError, "integrations_live", call)
		self.client.get_transaction_by_session_id.assert_not_called()
		check_payments.frappe.enqueue.assert_not_called()

	def test_it_is_off_unless_the_sites_own_config_turns_it_on(self):
		cases = [
			*((value, True) for value in (1, True, "1", "true", "TRUE", " Yes ", "on")),
			*((value, False) for value in (None, 0, 2, False, "", "0", "false", "no", "off", "live", [1])),
		]
		for value, expected in cases:
			with self.subTest(value=value), patch.object(live, "read_setting", return_value=value):
				self.assertEqual(live.integrations_live(), expected)

	def test_it_is_read_from_the_sites_own_config_not_the_benchs(self):
		with (
			patch.object(live, "read_setting", read_setting),
			patch.dict(frappe.conf, {live.CONFIG_KEY: 1}),
			patch.object(frappe, "get_file_json", return_value={}) as read,
		):
			self.assertFalse(live.integrations_live())
			read.return_value = {live.CONFIG_KEY: "on"}
			self.assertTrue(live.integrations_live())
		self.assertEqual(read.call_args.args[0], frappe.get_site_path("site_config.json"))

	def test_a_skip_is_logged_once_a_run(self):
		self.add_order()
		with (
			patch.dict(frappe.flags, {"polish_payments_skipped": set()}),
			patch.object(frappe, "logger") as logger,
		):
			# The bench's level in production, which the skip raises to warnings
			logger.return_value.level = logging.ERROR
			check_payments.check_payments()
			check_payments.check_payments()
		logger.return_value.warning.assert_called_once()
		logger.return_value.setLevel.assert_called_with(logging.WARNING)
