from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from polish_payments.przelewy24.client import PRODUCTION_URL, SANDBOX_URL, Przelewy24Client, Przelewy24Error


def answer(status_code=200, body=None, text=None):
	response = MagicMock(spec=requests.Response)
	response.status_code = status_code
	response.ok = status_code < 400
	response.reason = ""
	response.headers = {}
	response.text = text if text is not None else frappe.as_json(body)
	if text is not None:
		response.json.side_effect = ValueError("not JSON")
	else:
		response.json.return_value = body
	return response


class TestClient(IntegrationTestCase):
	def setUp(self):
		self.client = Przelewy24Client("12345", " key ")
		patcher = patch.object(self.client.session, "get")
		self.get = patcher.start()
		self.addCleanup(patcher.stop)
		sleeper = patch("polish_payments.przelewy24.client.sleep")
		self.sleep = sleeper.start()
		self.addCleanup(sleeper.stop)

	def test_it_asks_production_with_the_pos_id_and_report_key(self):
		self.assertEqual(self.client.session.auth, ("12345", "key"))
		self.assertEqual(self.client.base_url, PRODUCTION_URL)
		self.assertEqual(Przelewy24Client("1", "k", sandbox=True).base_url, SANDBOX_URL)

	def test_a_transaction_is_read_from_its_data(self):
		self.get.return_value = answer(body={"data": {"orderId": 5, "status": 2}, "responseCode": 0})
		self.assertEqual(self.client.get_transaction_by_session_id("8763_ab/c"), {"orderId": 5, "status": 2})
		self.assertEqual(self.get.call_args.args[0], PRODUCTION_URL + "transaction/by/sessionId/8763_ab%2Fc")

	def test_a_transaction_przelewy24_does_not_know_is_none(self):
		self.get.return_value = answer(404, {"error": "Transaction not found", "responseCode": 0})
		self.assertIsNone(self.client.get_transaction_by_session_id("8763_x"))

	def test_an_answer_without_the_transaction_is_an_error(self):
		for response in (answer(body={"responseCode": 0}), answer(body=[1]), answer(text="<html>")):
			with self.subTest(text=response.text):
				self.get.return_value = response
				self.assertRaises(Przelewy24Error, self.client.get_transaction_by_session_id, "8763_x")

	def test_refused_credentials_are_an_error_with_przelewy24s_reason(self):
		self.get.return_value = answer(401, {"error": "Incorrect authentication", "code": 401})
		with self.assertRaisesRegex(Przelewy24Error, "Incorrect authentication"):
			self.client.get_transaction_by_session_id("8763_x")
		self.get.assert_called_once()

	def test_a_busy_or_failing_przelewy24_is_asked_again(self):
		self.get.side_effect = [answer(503, {}), answer(429, {}), answer(body={"data": {"status": 0}})]
		self.assertEqual(self.client.get_transaction_by_session_id("8763_x"), {"status": 0})
		self.assertEqual(self.get.call_count, 3)

	def test_a_connection_that_keeps_dropping_is_an_error(self):
		self.get.side_effect = requests.ConnectionError("down")
		self.assertRaises(Przelewy24Error, self.client.get_transaction_by_session_id, "8763_x")
		self.assertEqual(self.get.call_count, 4)

	def test_access(self):
		self.get.return_value = answer(body={"data": True, "error": ""})
		self.assertTrue(self.client.test_access())
		self.assertEqual(self.get.call_args.args[0], PRODUCTION_URL + "testAccess")
		self.get.return_value = answer(401, {"error": "Incorrect authentication"})
		self.assertFalse(self.client.test_access())


class TestClientFromSettings(IntegrationTestCase):
	def test_a_masked_report_key_is_read_from_the_stored_password(self):
		settings = frappe.get_doc("Przelewy24 Settings")
		settings.pos_id = "777"
		settings.report_key = "*****"
		settings.sandbox = 1
		with patch.object(type(settings), "get_password", return_value="stored") as get_password:
			client = Przelewy24Client.from_settings(settings)
		get_password.assert_called_once()
		self.assertEqual(client.session.auth, ("777", "stored"))
		self.assertEqual(client.base_url, SANDBOX_URL)

	def test_a_report_key_typed_in_is_taken(self):
		settings = frappe.get_doc("Przelewy24 Settings")
		settings.pos_id = "777"
		settings.report_key = "typed"
		self.assertEqual(Przelewy24Client.from_settings(settings).session.auth, ("777", "typed"))
