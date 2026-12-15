import json
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_system_timezone, getdate, today

from polish_payments.processors import NEEDS_REVIEW, PAID, WAITING
from polish_payments.przelewy24 import check as przelewy24
from polish_payments.przelewy24.check import (
	parse_fee,
	parse_transaction_date,
	parse_whole_number,
	to_grosze,
)

YESTERDAY = add_days(today(), -1)
# As Przelewy24 writes its dates: YYYYMMDDHHMM, in Poland's time
YESTERDAY_COMPACT = getdate(YESTERDAY).strftime("%Y%m%d")


def make_wc_order(total="1234.50", currency="PLN", **meta):
	meta = {"_p24_order_session_id": "7001_abc", **meta}
	return _dict(
		{
			"payment_method": "przelewy24",
			"total": total,
			"currency": currency,
			"meta_data": json.dumps([{"id": 1, "key": key, "value": value} for key, value in meta.items()]),
		}
	)


def make_transaction(**values):
	return {
		"orderId": 316000123,
		"sessionId": "7001_abc",
		"status": 2,
		"amount": 123450,
		"currency": "PLN",
		"date": f"{YESTERDAY_COMPACT}0955",
		"dateOfTransaction": f"{YESTERDAY_COMPACT}1000",
		"clientEmail": "buyer@example.com",
		"batchId": 0,
		"fee": "0",
		**values,
	}


def read(transaction=None, wc_order=None):
	wc_order = wc_order or make_wc_order()
	return przelewy24.read_transaction(
		transaction or make_transaction(), "7001_abc", wc_order, przelewy24.get_meta(wc_order)
	)


class TestReadingTheTransaction(IntegrationTestCase):
	def test_a_paid_transaction_of_the_orders_total_is_paid(self):
		result = read()
		self.assertEqual(result.status, PAID)
		self.assertEqual(result.external_id, "316000123")
		self.assertEqual(result.amount, 1234.5)
		self.assertEqual(result.currency, "PLN")
		self.assertEqual(result.processor_status, "2 paid")
		self.assertEqual(getdate(result.paid_at), getdate(YESTERDAY))
		# The customer's data isn't kept
		self.assertNotIn("clientEmail", result.details)
		self.assertEqual(result.details["orderId"], 316000123)

	def test_it_keeps_what_przelewy24_kept_of_the_payment(self):
		# As Przelewy24 gives it: a string, in grosze (order 8681's)
		self.assertEqual(read(make_transaction(fee="8573")).fee, 85.73)
		self.assertIsNone(read().fee)

	def test_numbers_given_as_text_are_read(self):
		result = read(make_transaction(orderId="316000123", amount="123450", status="2"))
		self.assertEqual((result.status, result.external_id, result.amount), (PAID, "316000123", 1234.5))

	def test_no_payment_yet_waits(self):
		result = read(make_transaction(status=0, orderId=0, dateOfTransaction=None))
		self.assertEqual((result.status, result.external_id), (WAITING, None))

	def test_anything_else_needs_review(self):
		cases = {
			"advance payment": make_transaction(status=1),
			"returned": make_transaction(status=3),
			"an undocumented status": make_transaction(status=7),
			"a status that isn't a number": make_transaction(status="paid"),
			"another session": make_transaction(sessionId="7001_other"),
			"no orderId": make_transaction(orderId=None),
			"another amount": make_transaction(amount=123400),
			"a surcharge": make_transaction(amount=124950),
			"an amount in złoty": make_transaction(amount=1234.5),
			"a negative amount": make_transaction(amount=-123450),
			"no amount": make_transaction(amount=None),
			"another currency": make_transaction(currency="EUR"),
			"no currency": make_transaction(currency=""),
			"no date": make_transaction(dateOfTransaction=None),
			"a date that can't be read": make_transaction(dateOfTransaction="12.10.2026 10:00"),
			"a date in the future": make_transaction(dateOfTransaction=f"{add_days(today(), 2)} 10:00:00"),
		}
		for case, transaction in cases.items():
			with self.subTest(case=case):
				result = read(transaction)
				self.assertEqual(result.status, NEEDS_REVIEW, result.message)
				self.assertTrue(result.message)
				self.assertIsNone(result.amount)

	def test_a_returned_payment_is_marked_refunded(self):
		self.assertTrue(read(make_transaction(status=3)).refunded)
		for status in (0, 1, 2):
			with self.subTest(status=status):
				self.assertFalse(read(make_transaction(status=status)).refunded)

	def test_an_orderid_other_than_the_plugins_needs_review(self):
		result = read(wc_order=make_wc_order(_p24_order_id="316000999"))
		self.assertEqual(result.status, NEEDS_REVIEW)
		self.assertEqual(read(wc_order=make_wc_order(_p24_order_id="316000123")).status, PAID)

	def test_an_order_whose_total_can_not_be_read_needs_review(self):
		self.assertEqual(read(wc_order=make_wc_order(total="abc")).status, NEEDS_REVIEW)
		self.assertEqual(read(wc_order=make_wc_order(total="1234.505")).status, NEEDS_REVIEW)


class TestCheck(IntegrationTestCase):
	def check(self, wc_order, transaction):
		client = MagicMock()
		client.get_transaction_by_session_id.return_value = transaction
		with patch.object(przelewy24, "get_client", return_value=client):
			result = przelewy24.check(_dict(name="SAL-ORD-1"), wc_order)
		return result, client

	def test_it_asks_by_the_orders_session_id(self):
		result, client = self.check(make_wc_order(), make_transaction())
		client.get_transaction_by_session_id.assert_called_once_with("7001_abc", reference_name="SAL-ORD-1")
		self.assertEqual(result.status, PAID)

	def test_an_order_without_a_session_id_needs_review_without_asking(self):
		result, client = self.check(make_wc_order(_p24_order_session_id=""), make_transaction())
		self.assertEqual(result.status, NEEDS_REVIEW)
		client.get_transaction_by_session_id.assert_not_called()

	def test_a_transaction_przelewy24_does_not_know_needs_review(self):
		result, _client = self.check(make_wc_order(), None)
		self.assertEqual(result.status, NEEDS_REVIEW)


class TestParsing(IntegrationTestCase):
	def test_dates(self):
		system = ZoneInfo(get_system_timezone())
		warsaw = ZoneInfo("Europe/Warsaw")

		def local(text, zone):
			return datetime.fromisoformat(text).replace(tzinfo=zone).astimezone(system).replace(tzinfo=None)

		# As Przelewy24 writes them (order 8681's, which the shop shows as paid at 22:27:59 in Poland)
		self.assertEqual(parse_transaction_date("202611302227"), local("2026-11-30 22:27:00", warsaw))
		self.assertEqual(parse_transaction_date("20260710140322"), local("2026-07-10 14:03:22", warsaw))
		self.assertEqual(parse_transaction_date(202611302227), local("2026-11-30 22:27:00", warsaw))
		self.assertEqual(parse_transaction_date("2026-12-10 14:03:22"), local("2026-12-10 14:03:22", warsaw))
		self.assertEqual(parse_transaction_date("2026-12-10T14:03:22"), local("2026-12-10 14:03:22", warsaw))
		self.assertEqual(
			parse_transaction_date("2026-12-10T13:03:22Z"), local("2026-12-10 13:03:22", ZoneInfo("UTC"))
		)
		self.assertEqual(
			parse_transaction_date("2026-07-10T14:03:22+02:00"), local("2026-07-10 14:03:22", warsaw)
		)
		for value in (None, "", "10.12.2026", "202613302227", "2026113022", "yesterday", 1797076285):
			with self.subTest(value=value):
				self.assertIsNone(parse_transaction_date(value))

	def test_whole_numbers(self):
		self.assertEqual(parse_whole_number(12), 12)
		self.assertEqual(parse_whole_number("12"), 12)
		self.assertEqual(parse_whole_number(12.0), 12)
		for value in (True, 12.5, "12.5", "-1", None, "", "x"):
			with self.subTest(value=value):
				self.assertIsNone(parse_whole_number(value))

	def test_fees(self):
		self.assertEqual(parse_fee("8573"), 85.73)
		self.assertEqual(parse_fee(13152), 131.52)
		for value in (None, "", "0", 0, "85.73", "-1", "x"):
			with self.subTest(value=value):
				self.assertIsNone(parse_fee(value))

	def test_grosze(self):
		self.assertEqual(to_grosze("1234.50"), 123450)
		self.assertEqual(to_grosze(1234.5), 123450)
		self.assertEqual(to_grosze("13999"), 1399900)
		for value in ("1.005", "", None, "abc", "NaN"):
			with self.subTest(value=value):
				self.assertIsNone(to_grosze(value))
