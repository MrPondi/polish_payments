"""
Przelewy24's sandbox (sandbox.przelewy24.pl), for real: the app's own client, Przelewy24 Settings' check of the
credentials and the hourly check of an order, with the credentials of a sandbox account (Przelewy24 gives one
on request, with a panel of its own at sandbox.przelewy24.pl).

Secrets: P24_SANDBOX_MERCHANT_ID, P24_SANDBOX_REPORT_KEY (the sandbox panel's key for reports, "Klucz do
raportów", which the REST API takes), P24_SANDBOX_CRC (its CRC key, which signs a registration as it signs
Przelewy24's notifications), and P24_SANDBOX_POS_ID when the POS ID isn't the merchant ID.

The settings are built from them inside the test's transaction, which is rolled back: never kept on the site.
The app only reads Przelewy24; to have a transaction to read, the tests register one themselves, in the sandbox
only, marked as a live test. Nobody pays it, so it stays at status 0 until the sandbox lets it lapse:
Przelewy24 has no call to cancel a transaction that wasn't paid. A paid one needs a person to pay it on the
sandbox's page, and Przelewy24's notifications reach the shop's plugin, never a runner, so the paid answer is
not tested here: what Przelewy24 says of a transaction is read through its status call instead.
"""

import hashlib
import json
import os
from uuid import uuid4

import frappe
import httpx
from frappe import _dict

from polish_payments.processors import WAITING
from polish_payments.przelewy24 import check as przelewy24
from polish_payments.przelewy24.client import SANDBOX_URL, Przelewy24Client, get_client
from polish_payments.tests.live import LiveTestCase

SETTINGS = "Przelewy24 Settings"
# The amount of the transactions registered, in grosze
AMOUNT = 123
TIMEOUT = 30


def sandbox_credentials() -> tuple[str, str, str]:
	"""
	The sandbox account's merchant ID, POS ID and report key
	"""
	merchant_id = LiveTestCase.secret("P24_SANDBOX_MERCHANT_ID")
	pos_id = os.environ.get("P24_SANDBOX_POS_ID", "").strip() or merchant_id
	return merchant_id, pos_id, LiveTestCase.secret("P24_SANDBOX_REPORT_KEY")


def save_sandbox_settings() -> None:
	"""
	Przelewy24 Settings with the sandbox's credentials, enabled, in the test's transaction: saving asks the
	sandbox whether it takes them
	"""
	merchant_id, pos_id, report_key = sandbox_credentials()
	settings = frappe.get_doc(SETTINGS)
	settings.update(
		{
			"enabled": 1,
			"merchant_id": merchant_id,
			"pos_id": pos_id,
			"report_key": report_key,
			"log_all_requests": 0,
		}
	)
	settings.save()
	forget_client()


def forget_client() -> None:
	# The client of the settings is kept for a request, which a test run is
	frappe.local.request_cache.pop(get_client.__wrapped__, None)


def sign(fields: dict, crc: str) -> str:
	"""
	Przelewy24's signature: SHA-384 of the fields and the CRC key as JSON, as PHP's json_encode writes it with
	JSON_UNESCAPED_UNICODE and JSON_UNESCAPED_SLASHES. A registration and a notification are signed alike, each
	with fields of its own.
	"""
	text = json.dumps({**fields, "crc": crc}, separators=(",", ":"), ensure_ascii=False)
	return hashlib.sha384(text.encode()).hexdigest()


def register_transaction(session_id: str, crc: str) -> httpx.Response:
	"""
	Register a transaction in the sandbox, as the shop's plugin does at checkout. Only the sandbox: the app never
	registers one.
	"""
	merchant_id, pos_id, report_key = sandbox_credentials()
	fields = {"sessionId": session_id, "merchantId": int(merchant_id), "amount": AMOUNT, "currency": "PLN"}
	return httpx.post(
		SANDBOX_URL + "transaction/register",
		auth=(pos_id, report_key),
		json={
			**fields,
			"posId": int(pos_id),
			"description": "polish_payments live test, not an order",
			"email": "live-test@example.com",
			"country": "PL",
			"language": "pl",
			"urlReturn": "https://example.com/",
			"sign": sign(fields, crc),
		},
		timeout=TIMEOUT,
	)


def new_session_id() -> str:
	return f"polish-payments-live-test-{uuid4().hex}"


class TestPrzelewy24SandboxAccess(LiveTestCase):
	secrets = ("P24_SANDBOX_MERCHANT_ID", "P24_SANDBOX_REPORT_KEY")

	def setUp(self):
		frappe.db.savepoint("przelewy24_sandbox_access_test")
		self.addCleanup(frappe.db.rollback, save_point="przelewy24_sandbox_access_test")
		self.addCleanup(forget_client)

	def test_the_client_asks_the_sandbox(self):
		self.assertEqual(Przelewy24Client("1", "key").base_url, SANDBOX_URL)

	def test_the_settings_take_the_sandbox_credentials(self):
		save_sandbox_settings()
		self.assertTrue(frappe.db.get_single_value(SETTINGS, "enabled"))

	def test_a_wrong_report_key_is_refused(self):
		_merchant_id, pos_id, report_key = sandbox_credentials()
		self.assertFalse(Przelewy24Client(pos_id, f"{report_key}-wrong").test_access())

	def test_a_session_przelewy24_does_not_know_is_none(self):
		_merchant_id, pos_id, report_key = sandbox_credentials()
		client = Przelewy24Client(pos_id, report_key)
		self.assertIsNone(client.get_transaction_by_session_id(new_session_id()))


class TestPrzelewy24SandboxTransaction(LiveTestCase):
	secrets = ("P24_SANDBOX_MERCHANT_ID", "P24_SANDBOX_REPORT_KEY", "P24_SANDBOX_CRC")

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.crc = cls.secret("P24_SANDBOX_CRC")
		save_sandbox_settings()
		cls.addClassCleanup(forget_client)
		cls.session_id = new_session_id()
		response = register_transaction(cls.session_id, cls.crc)
		if not response.is_success:
			raise AssertionError(
				f"The sandbox didn't register a transaction ({response.status_code}): {response.text[:500]}"
			)
		cls.token = (response.json().get("data") or {}).get("token")

	def test_the_registration_signed_with_the_crc_key_is_taken(self):
		self.assertTrue(self.token)

	def test_a_registration_signed_with_another_key_is_refused(self):
		response = register_transaction(new_session_id(), f"{self.crc}-wrong")
		self.assertFalse(response.is_success, response.text[:500])

	def test_the_client_reads_the_registered_transaction(self):
		transaction = get_client().get_transaction_by_session_id(self.session_id)
		self.assertIsNotNone(transaction, "The sandbox doesn't know the transaction it registered")
		self.assertEqual(transaction.get("sessionId"), self.session_id)
		self.assertEqual(
			przelewy24.parse_whole_number(transaction.get("status")), przelewy24.STATUS_NO_PAYMENT
		)
		self.assertEqual(przelewy24.parse_whole_number(transaction.get("amount")), AMOUNT)
		self.assertEqual(transaction.get("currency"), "PLN")

	def test_the_check_of_an_unpaid_order_waits(self):
		wc_order = _dict(
			{
				"payment_method": "przelewy24",
				"total": f"{AMOUNT / 100:.2f}",
				"currency": "PLN",
				"meta_data": [{"key": przelewy24.SESSION_ID_KEY, "value": self.session_id}],
			}
		)
		result = przelewy24.check(_dict(name="SAL-ORD-LIVE-TEST"), wc_order)
		self.assertEqual(result.status, WAITING, result.message)
		self.assertEqual(result.processor_status, "0 no payment")
		self.assertEqual(result.details.get("sessionId"), self.session_id)
