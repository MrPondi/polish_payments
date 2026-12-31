from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import today

from polish_payments import booking
from polish_payments.booking import book_advance_payment
from polish_payments.payment_methods import PRZELEWY24, SETTINGS
from polish_payments.polish_payments.doctype.payment_confirmation.payment_confirmation import (
	mark_issue_checked,
)
from polish_payments.tasks import check_payments, invoices, proformas, sweep
from polish_payments.tasks.invoices import check_invoiceable, make_invoice
from polish_payments.tasks.test_check_payments import CheckCase
from polish_payments.tests.fixtures import make_import_log, set_integrations_live

# What an order's lock does around what is done for it
LOCKED = ["lock", "commit", "commit", "unlock"]


class SweepCase(CheckCase):
	def setUp(self):
		super().setUp()
		# The jobs queued after commit, which a test never reaches: it runs the sweep itself
		self.patch(frappe, "enqueue")
		self.patch(sweep, "commit")
		self.patch(sweep, "rollback")

	def book_by_hand(self, sales_order, reference_no="BY-HAND-7001", amount=1234.5):
		return book_advance_payment(
			frappe.get_doc("Sales Order", sales_order),
			mode_of_payment=PRZELEWY24,
			amount=amount,
			paid_on=today(),
			reference_no=reference_no,
		).name

	def get_comments(self, sales_order) -> list[str]:
		return frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Sales Order",
				"reference_name": sales_order,
				"comment_type": "Comment",
			},
			pluck="content",
		)

	def has_invoice(self, sales_order) -> bool:
		return bool(
			frappe.get_all(
				"Sales Invoice Item", filters={"sales_order": sales_order, "docstatus": ["<", 2]}, limit=1
			)
		)


class TestUninvoiced(SweepCase):
	def test_a_paid_order_whose_invoice_failed_is_invoiced_again(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		with patch.object(
			invoices, "create_invoice", side_effect=frappe.ValidationError("No income account")
		):
			self.assertIsNone(make_invoice(sales_order.name))
		self.assertEqual(sweep.get_uninvoiced_orders(), [sales_order.name])
		self.assertEqual(sweep.get_uninvoiced_orders_card()["value"], 1)

		sweep.sweep()
		self.assertTrue(self.has_invoice(sales_order.name))
		self.assertEqual(sweep.get_uninvoiced_orders(), [])

	def test_one_it_still_can_not_invoice_stays_listed(self):
		sales_order = self.add_order()
		frappe.db.set_value("Customer", sales_order.customer, "tax_id", "PL5260250995")
		check_payments.check_payments()
		sweep.sweep()
		sweep.sweep()
		self.assertFalse(self.has_invoice(sales_order.name))
		self.assertEqual(sweep.get_uninvoiced_orders(), [sales_order.name])
		card = sweep.get_uninvoiced_orders_card()
		self.assertEqual(card["route"], ["List", "Sales Order"])
		self.assertEqual(card["route_options"], {"name": ["in", [sales_order.name]]})
		# Asked every day, it says so once
		self.assertEqual(len([c for c in self.get_comments(sales_order.name) if "NIP" in c]), 1)

	def test_not_an_order_paid_by_hand_in_part_or_waiting_for_its_receipt(self):
		by_hand = self.add_order(woocommerce_id=7001)
		self.book_by_hand(by_hand.name)
		in_part = self.add_order(woocommerce_id=7002, transaction={"amount": 100000})
		self.book_by_hand(in_part.name, reference_no="PART-7002", amount=100)
		frappe.db.set_single_value(SETTINGS, "print_receipts_before_invoices", 1)
		consumer = self.add_order(woocommerce_id=7003)
		check_payments.check_payments()
		self.assert_booked(consumer.name)
		self.assertEqual(sweep.get_uninvoiced_orders(), [])
		sweep.sweep()
		self.assertFalse(any(self.has_invoice(so.name) for so in (by_hand, in_part, consumer)))

	def test_not_an_order_an_order_import_made(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		make_import_log(sales_order)
		self.assertEqual(sweep.get_uninvoiced_orders(), [])
		sweep.sweep()
		self.assertFalse(self.has_invoice(sales_order.name))


class TestMissingProforma(SweepCase):
	def test_the_sweep_queues_the_missing_proformas_again(self):
		with patch.object(proformas, "enqueue_missing_proformas") as enqueue_missing_proformas:
			sweep.sweep()
		enqueue_missing_proformas.assert_called_once_with()


class TestPaidByHand(SweepCase):
	def add_order_needing_review(self, **values):
		# Przelewy24's amount isn't the order's total
		sales_order = self.add_order(transaction={"amount": 123400}, **values)
		check_payments.check_payments()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")
		return sales_order

	def test_needs_review_booked_by_hand_since_is_paid_by_hand(self):
		sales_order = self.add_order_needing_review()
		self.assertEqual(sweep.get_state("needs_review")["count"], 1)
		payment = self.book_by_hand(sales_order.name)

		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Paid by Hand")
		self.assertEqual(confirmation.payment_entry, payment)
		self.assertIn(payment, confirmation.message)
		# What Przelewy24 says now is kept
		self.assertEqual(confirmation.processor_status, "2 paid")
		self.assertEqual(sweep.get_state("needs_review")["count"], 0)
		# The app books nothing more, and leaves its invoice to people
		self.assertEqual(self.get_payment_entries(sales_order.name), [payment])
		self.assertEqual(
			check_invoiceable(frappe.get_doc("Sales Order", sales_order.name))[0],
			"no payment of Polish Payments' pays it",
		)
		self.assertNotIn(sales_order.name, sweep.get_uninvoiced_orders())

	def test_it_is_the_payment_entry_of_the_transaction_when_a_person_gave_its_id(self):
		sales_order = self.add_order_needing_review()
		self.book_by_hand(sales_order.name, reference_no="OTHER-7001", amount=34.5)
		payment = self.book_by_hand(sales_order.name, reference_no="316 000 123", amount=1200)
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).payment_entry, payment)

	def test_not_for_an_order_an_order_import_made(self):
		sales_order = self.add_order_needing_review()
		make_import_log(sales_order)
		self.book_by_hand(sales_order.name)
		self.client.reset_mock()
		sweep.sweep()
		self.client.get_transaction_by_session_id.assert_not_called()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")

	def test_one_still_unpaid_stays_for_a_person(self):
		sales_order = self.add_order_needing_review()
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")

	def test_one_paid_in_part_by_hand_stays_for_a_person(self):
		sales_order = self.add_order_needing_review()
		self.book_by_hand(sales_order.name, amount=1000)
		self.client.reset_mock()
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")
		self.assertEqual(sweep.get_state(sweep.UNSETTLED)["count"], 0)

		# The rest, paid by hand too, pays it in full
		self.book_by_hand(sales_order.name, reference_no="BY-HAND-REST", amount=234.5)
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Paid by Hand")

	def test_nothing_is_asked_while_integrations_are_off_and_it_is_listed_until_it_is(self):
		sales_order = self.add_order_needing_review()
		self.book_by_hand(sales_order.name)
		self.client.reset_mock()
		set_integrations_live(self, False)
		sweep.sweep()
		self.client.get_transaction_by_session_id.assert_not_called()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Needs Review")
		self.assertEqual(sweep.get_state(sweep.UNSETTLED)["names"], [confirmation.name])

		# Asked the next day
		set_integrations_live(self, True)
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Paid by Hand")
		self.assertEqual(sweep.get_state(sweep.UNSETTLED)["count"], 0)

	def test_one_whose_shop_order_does_not_load_is_asked_again_and_listed(self):
		sales_order = self.add_order_needing_review()
		self.book_by_hand(sales_order.name)
		wc_order = self.wc_orders.pop(sales_order.woocommerce_id)
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Needs Review")
		self.assertEqual(sweep.get_state(sweep.UNSETTLED)["names"], [confirmation.name])
		self.wc_orders[sales_order.woocommerce_id] = wc_order
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Paid by Hand")

	def test_one_przelewy24_refuses_to_answer_about_is_settled_all_the_same(self):
		from polish_payments.przelewy24.client import Przelewy24AnswerError

		sales_order = self.add_order_needing_review()
		# Parked by the hourly check
		frappe.db.set_value(
			"Payment Confirmation",
			self.get_confirmation(sales_order.name).name,
			{"issue": check_payments.REQUEST_FAILED, "issue_message": "400: bad session"},
		)
		self.book_by_hand(sales_order.name)
		self.client.get_transaction_by_session_id.side_effect = Przelewy24AnswerError("400: bad session")
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Paid by Hand")
		self.assertIn("400: bad session", confirmation.message)
		# Nothing is left to ask about it
		self.assertFalse(confirmation.issue)

	def test_a_processor_that_can_not_be_asked_leaves_it(self):
		from polish_payments.przelewy24.client import Przelewy24Error

		sales_order = self.add_order_needing_review()
		self.book_by_hand(sales_order.name)
		self.client.get_transaction_by_session_id.side_effect = Przelewy24Error("down")
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).status, "Needs Review")
		sweep.rollback.assert_called()


class TestRisenTotal(SweepCase):
	def test_a_total_that_rose_after_booking_is_flagged_and_only_flagged(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		# conduit's Update Items raised the order's total
		frappe.db.set_value("Sales Order", sales_order.name, "grand_total", 1500)

		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.issue), ("Booked", "Total Rose"))
		self.assertIn("265,50", confirmation.issue_message.replace(".", ","))
		self.assertEqual(sweep.get_state("total_rose")["names"], [confirmation.name])
		self.assertEqual(sweep.get_risen_totals_card()["value"], 1)
		self.assertEqual(len([c for c in self.get_comments(sales_order.name) if "rose" in c]), 1)
		# Nothing is booked or invoiced for it
		self.assertEqual(len(self.get_payment_entries(sales_order.name)), 1)
		self.assertFalse(self.has_invoice(sales_order.name))

		# Flagged once, listed until a person marks it dealt with
		sweep.sweep()
		self.assertEqual(len([c for c in self.get_comments(sales_order.name) if "rose" in c]), 1)
		mark_issue_checked(confirmation.name)
		self.assertEqual(sweep.get_state("total_rose")["count"], 0)

	def test_the_flag_goes_once_the_order_owes_nothing_again(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		frappe.db.set_value("Sales Order", sales_order.name, "grand_total", 1500)
		sweep.sweep()
		frappe.db.set_value("Sales Order", sales_order.name, "grand_total", 1234.5)
		sweep.sweep()
		self.assertFalse(self.get_confirmation(sales_order.name).issue)

	def test_not_once_invoiced_as_the_invoice_takes_the_advance(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assertTrue(make_invoice(sales_order.name))
		# The invoice takes the advance, and the Sales Order still counts it as paid
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "advance_paid"), 1234.5)
		sweep.sweep()
		self.assertFalse(self.get_confirmation(sales_order.name).issue)

	def test_nor_once_its_payment_was_cancelled(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		confirmation = self.get_confirmation(sales_order.name)
		frappe.get_doc("Payment Entry", confirmation.payment_entry).cancel()
		sweep.sweep()
		self.assertFalse(self.get_confirmation(sales_order.name).issue)

	def test_nor_for_a_closed_order(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		frappe.db.set_value("Sales Order", sales_order.name, {"grand_total": 1500, "status": "Closed"})
		sweep.sweep()
		self.assertFalse(self.get_confirmation(sales_order.name).issue)


class TestRefund(SweepCase):
	def refund(self, woocommerce_id=7001):
		self.transactions[f"{woocommerce_id}_abc"]["status"] = 3

	def test_a_refund_after_booking_is_flagged_and_the_order_is_not_invoiced(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.refund()

		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.issue), ("Booked", "Refunded"))
		self.assertIn("3 returned", confirmation.issue_message)
		self.assertEqual(sweep.get_refunds_card()["value"], 1)
		# Only flagged: the payment stays booked, and the app leaves the invoice to a person
		self.assertEqual(frappe.db.get_value("Payment Entry", confirmation.payment_entry, "docstatus"), 1)
		self.assertFalse(self.has_invoice(sales_order.name))
		self.assertIsNone(make_invoice(sales_order.name))
		self.assertIn("refunded", check_invoiceable(frappe.get_doc("Sales Order", sales_order.name))[0])
		self.assertEqual(sweep.get_uninvoiced_orders(), [])

		# Marked dealt with, it leaves the list, and the usual rules apply again: a person who kept the payment
		# has the order invoiced
		mark_issue_checked(confirmation.name)
		self.assertEqual(sweep.get_state("refunded")["count"], 0)
		sweep.sweep()
		self.assertTrue(self.has_invoice(sales_order.name))

	def test_a_payment_still_paid_is_only_asked(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.client.reset_mock()
		sweep.sweep()
		self.client.get_transaction_by_session_id.assert_called_once()
		self.assertFalse(self.get_confirmation(sales_order.name).issue)

	def test_payments_booked_before_the_lookback_are_not_asked(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		frappe.db.set_value(
			"Payment Confirmation", self.get_confirmation(sales_order.name).name, "paid_at", "2020-01-01"
		)
		self.client.reset_mock()
		sweep.sweep()
		self.client.get_transaction_by_session_id.assert_not_called()

	def test_a_refund_check_przelewy24_answers_oddly_is_logged_and_asked_again(self):
		from polish_payments.przelewy24.client import Przelewy24AnswerError

		sales_order = self.add_order()
		check_payments.check_payments()
		frappe.log_error.reset_mock()
		self.client.get_transaction_by_session_id.side_effect = Przelewy24AnswerError("400: bad session")
		sweep.sweep()
		frappe.log_error.assert_called_once()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.status, "Booked")
		self.assertFalse(confirmation.issue)

	def test_a_refund_of_a_payment_booked_by_hand_is_flagged_too(self):
		sales_order = self.add_order(transaction={"amount": 123400})
		check_payments.check_payments()
		self.book_by_hand(sales_order.name)
		self.refund()
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.issue), ("Paid by Hand", "Refunded"))


class TestRefundedAndTotalRose(SweepCase):
	"""
	A payment refunded whose order's total rose too: both flags in one, which neither undoes, and listed with the
	payments to review, as it is odd
	"""

	refund = TestRefund.refund

	def rise(self, sales_order, grand_total=1500):
		frappe.db.set_value("Sales Order", sales_order.name, "grand_total", grand_total)

	def get_lists(self, confirmation) -> set[str]:
		return {
			state
			for state in ("needs_review", "total_rose", "refunded")
			if confirmation in sweep.get_state(state)["names"]
		}

	def test_both_are_flagged_and_listed_to_review(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		self.refund()

		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual((confirmation.status, confirmation.issue), ("Booked", "Refunded and Total Rose"))
		self.assertIn("3 returned", confirmation.issue_message)
		self.assertIn("rose", confirmation.issue_message)
		self.assertEqual(self.get_lists(confirmation.name), {"needs_review", "total_rose", "refunded"})
		self.assertIn(confirmation.name, sweep.get_payments_to_review_card()["route_options"]["name"][1])
		# A refund: the app doesn't invoice the order
		self.assertTrue(invoices.get_refunded_confirmation(sales_order.name))

		# Each day the same: no flip, and a comment each once
		comments = self.get_comments(sales_order.name)
		sweep.sweep()
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).issue, "Refunded and Total Rose")
		self.assertEqual(self.get_comments(sales_order.name), comments)

	def test_a_persons_mark_lasts(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		self.refund()
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		mark_issue_checked(confirmation.name)

		sweep.sweep()
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.issue, "Refunded and Total Rose")
		self.assertTrue(confirmation.issue_checked_on)
		self.assertEqual(self.get_lists(confirmation.name), set())
		self.assertIsNone(invoices.get_refunded_confirmation(sales_order.name))

	def test_a_total_that_rose_first_is_kept_when_the_refund_comes(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).issue, "Total Rose")

		self.refund()
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.issue, "Refunded and Total Rose")
		self.assertIn("rose", confirmation.issue_message)

	def refund_and_mark(self, sales_order):
		self.refund()
		sweep.sweep()
		mark_issue_checked(self.get_confirmation(sales_order.name).name)

	def assert_refund_dealt_with(self, sales_order):
		confirmation = self.get_confirmation(sales_order.name)
		self.assertTrue(confirmation.refund_checked_on)
		self.assertNotIn(confirmation.name, sweep.get_state("refunded")["names"])
		self.assertIsNone(invoices.get_refunded_confirmation(sales_order.name))
		return confirmation

	def test_a_refund_dealt_with_stays_so_while_the_total_rises_and_falls(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.refund_and_mark(sales_order)

		# The total rises since: both, its risen total a new issue for a person, its refund still dealt with
		self.rise(sales_order)
		sweep.sweep()
		confirmation = self.assert_refund_dealt_with(sales_order)
		self.assertEqual(confirmation.issue, "Refunded and Total Rose")
		self.assertFalse(confirmation.issue_checked_on)
		self.assertEqual(self.get_lists(confirmation.name), {"needs_review", "total_rose"})

		# It falls again before anyone looks: the refund alone, as dealt with as it was
		self.rise(sales_order, grand_total=1234.5)
		sweep.sweep()
		confirmation = self.assert_refund_dealt_with(sales_order)
		self.assertEqual(confirmation.issue, "Refunded")
		self.assertTrue(confirmation.issue_checked_on)
		self.assertEqual(self.get_lists(confirmation.name), set())

	def test_a_changed_amount_reopens_only_the_risen_total(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		self.refund()
		sweep.sweep()
		mark_issue_checked(self.get_confirmation(sales_order.name).name)

		self.rise(sales_order, grand_total=1600)
		sweep.sweep()
		confirmation = self.assert_refund_dealt_with(sales_order)
		self.assertEqual(confirmation.issue, "Refunded and Total Rose")
		self.assertIn("365,50", confirmation.issue_message.replace(".", ","))
		self.assertFalse(confirmation.issue_checked_on)
		self.assertEqual(self.get_lists(confirmation.name), {"needs_review", "total_rose"})

	def test_a_new_refund_opens_the_refund_again(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.refund_and_mark(sales_order)
		confirmation = self.get_confirmation(sales_order.name)
		sweep.flag_refund(
			confirmation.name, frappe._dict(name="Przelewy24"), frappe._dict(processor_status="3 returned")
		)
		confirmation.reload()
		self.assertFalse(confirmation.refund_checked_on or confirmation.issue_checked_on)
		self.assertTrue(invoices.get_refunded_confirmation(sales_order.name))

	def test_a_blank_line_in_the_processors_words_does_not_split_the_flags(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		said = "returned\n\nby the shop"
		sweep.flag_refund(
			confirmation.name, frappe._dict(name="Przelewy24"), frappe._dict(processor_status=said)
		)
		confirmation.reload()
		self.assertEqual(confirmation.issue, "Refunded and Total Rose")
		self.assertIn(said, confirmation.refund_message)

		# The next day the same, and once the total falls, the refund's own words alone
		sweep.sweep()
		self.assertEqual(self.get_confirmation(sales_order.name).issue_message, confirmation.issue_message)
		self.rise(sales_order, grand_total=1234.5)
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.issue, "Refunded")
		self.assertEqual(confirmation.issue_message, confirmation.refund_message)
		self.assertIn(said, confirmation.issue_message)

	def test_once_the_order_owes_nothing_again_the_refund_flag_stays_as_marked(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		self.refund()
		sweep.sweep()
		mark_issue_checked(self.get_confirmation(sales_order.name).name)

		self.rise(sales_order, grand_total=1234.5)
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		self.assertEqual(confirmation.issue, "Refunded")
		self.assertNotIn("rose", confirmation.issue_message)
		self.assertTrue(confirmation.issue_checked_on)

	def test_both_go_once_its_payment_is_cancelled(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.rise(sales_order)
		self.refund()
		sweep.sweep()
		confirmation = self.get_confirmation(sales_order.name)
		frappe.get_doc("Payment Entry", confirmation.payment_entry).cancel()
		# The hourly check takes the order up again: no longer Booked
		frappe.db.set_value("Payment Confirmation", confirmation.name, "status", "Waiting")
		sweep.sweep()
		self.assertFalse(self.get_confirmation(sales_order.name).issue)


class TestStuckPayments(SweepCase):
	def test_every_state_has_its_count_names_and_list(self):
		stuck = sweep.get_stuck_payments()
		self.assertEqual(set(stuck), set(sweep.STATES))
		for state, found in stuck.items():
			with self.subTest(state=state):
				self.assertEqual(found["count"], len(found["names"]))
				self.assertEqual(found["route"], ["List", found["doctype"]])
				self.assertTrue(found["route_options"])

	def test_a_card_at_0_opens_nothing(self):
		for state in sweep.STATES:
			found = {**sweep.get_state(state), "count": 0, "names": []}
			with self.subTest(state=state), patch.object(sweep, "get_state", return_value=found):
				self.assertEqual(
					sweep.get_card(state),
					{"value": 0, "fieldtype": "Int", "route": None, "route_options": {}},
				)

	def test_an_unknown_state_is_refused(self):
		self.assertRaises(frappe.ValidationError, sweep.get_state, "lost")

	def test_a_user_who_can_not_read_them_gets_nothing(self):
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		self.assertRaises(frappe.PermissionError, sweep.get_stuck_payments)

	def test_the_number_cards_call_them(self):
		from frappe.desk.doctype.number_card.number_card import NumberCard

		for name, method in (
			("Paid Orders Not Invoiced", "get_uninvoiced_orders_card"),
			("Totals Risen After Payment", "get_risen_totals_card"),
			("Refunds After Booking", "get_refunds_card"),
			("Payments to Review", "get_payments_to_review_card"),
		):
			with self.subTest(card=name):
				card: NumberCard = frappe.get_doc("Number Card", name)
				self.assertEqual(card.type, "Custom")
				self.assertEqual(card.method, f"polish_payments.tasks.sweep.{method}")
				self.assertIn("value", frappe.get_attr(card.method)(filters=None))


class TestMarkIssueChecked(SweepCase):
	def test_only_an_issue_is_marked(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assertRaises(
			frappe.ValidationError, mark_issue_checked, self.get_confirmation(sales_order.name).name
		)


class TestCommitsUnderTheLock(SweepCase):
	"""
	What a check or the sweep writes is committed once conduit's lock of the order is held, so it reads what the
	one that held it before did (or a payment would be booked twice), and before it is let go, so a pull
	waiting for the lock sees the payment (and closes, rather than cancels, an order the shop cancelled)
	"""

	def setUp(self):
		super().setUp()
		self.steps = []

		@contextmanager
		def filelock(*args, **kwargs):
			self.steps.append("lock")
			try:
				yield
			finally:
				self.steps.append("unlock")

		self.patch(booking, "filelock", side_effect=filelock)
		self.patch(booking, "commit", side_effect=lambda: self.steps.append("commit"))

	def test_a_booking_and_its_invoice(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.assert_booked(sales_order.name)
		self.assertEqual(self.steps, LOCKED)
		self.steps.clear()
		self.assertTrue(make_invoice(sales_order.name))
		self.assertEqual(self.steps, LOCKED)

	def test_what_failed_is_not_committed(self):
		sales_order = self.add_order()
		with self.assertRaises(frappe.ValidationError), booking.order_lock(sales_order.name):
			raise frappe.ValidationError("failed")
		self.assertEqual(self.steps, ["lock", "commit", "unlock"])

	def test_an_order_booked_while_the_check_waited_is_not_booked_again(self):
		sales_order = self.add_order()

		def book_meanwhile():
			# What the first commit makes visible: another check booked it and let the lock go
			booking.commit.side_effect = None
			self.book_by_hand(sales_order.name)

		booking.commit.side_effect = book_meanwhile
		check_payments.check_payments()
		self.assertEqual(len(booking.get_order_payments(sales_order.name)), 1)

	def test_the_sweeps_check_of_a_payment(self):
		sales_order = self.add_order()
		check_payments.check_payments()
		self.refund()
		self.steps.clear()
		sweep.recheck_confirmations()
		self.assertEqual(self.get_confirmation(sales_order.name).issue, "Refunded")
		self.assertEqual(self.steps, LOCKED)

	refund = TestRefund.refund
