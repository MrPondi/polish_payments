import ssl
from base64 import b64encode
from unittest.mock import patch

import frappe
import httpx
from frappe.tests import IntegrationTestCase

from polish_payments.processors import ProcessorUnavailable, UnexpectedAnswer
from polish_payments.przelewy24.client import (
	PRODUCTION_URL,
	SANDBOX_URL,
	Przelewy24AnswerError,
	Przelewy24Client,
	Przelewy24Error,
	Przelewy24Unavailable,
)


def answer(status_code=200, body=None, text=None, headers=None):
	if text is not None:
		return httpx.Response(status_code, text=text, headers=headers)
	return httpx.Response(status_code, json=body if body is not None else {}, headers=headers)


def ssl_error() -> httpx.ConnectError:
	"""
	An SSL error, as httpx raises it: a ConnectError caused by ssl's own
	"""
	try:
		try:
			raise ssl.SSLCertVerificationError("certificate verify failed")
		except ssl.SSLError as error:
			raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]") from error
	except httpx.ConnectError as error:
		return error


class FakePrzelewy24:
	"""
	Przelewy24 behind an httpx.MockTransport: gives its answers in turn, the last one ever after (an exception
	is raised, as httpx raises a failed connection), and keeps the requests it was sent
	"""

	def __init__(self, *answers):
		self.answers = list(answers) or [answer(body={"data": True})]
		self.requests: list[httpx.Request] = []

	def __call__(self, request: httpx.Request) -> httpx.Response:
		self.requests.append(request)
		given = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
		if isinstance(given, Exception):
			raise given
		return given

	@property
	def transport(self) -> httpx.MockTransport:
		return httpx.MockTransport(self)

	@property
	def urls(self) -> list[str]:
		return [str(request.url) for request in self.requests]


def basic_auth(user: str, password: str) -> str:
	return "Basic " + b64encode(f"{user}:{password}".encode()).decode()


class TestClient(IntegrationTestCase):
	def setUp(self):
		sleeper = patch("polish_payments.przelewy24.client.sleep")
		self.sleep = sleeper.start()
		self.addCleanup(sleeper.stop)

	def client(self, *answers, pos_id="12345", report_key=" key ") -> Przelewy24Client:
		self.przelewy24 = FakePrzelewy24(*answers)
		return Przelewy24Client(pos_id, report_key, transport=self.przelewy24.transport)

	def test_it_asks_production_with_the_pos_id_and_report_key(self):
		client = self.client()
		self.assertEqual(client.base_url, PRODUCTION_URL)
		self.assertTrue(client.test_access())
		(request,) = self.przelewy24.requests
		self.assertEqual(request.method, "GET")
		self.assertEqual(request.headers["Authorization"], basic_auth("12345", "key"))
		self.assertEqual(request.headers["Accept"], "application/json")

	def test_nothing_but_a_live_test_turns_production_off(self):
		client = self.client()
		self.assertRaises(TypeError, Przelewy24Client, "1", "k", sandbox=True)
		with self.assertRaises(AttributeError):
			client.base_url = SANDBOX_URL
		self.assertFalse(frappe.get_meta("Przelewy24 Settings").has_field("sandbox"))
		with patch.dict(frappe.conf, {"przelewy24_sandbox": 1, "sandbox": 1}):
			self.assertEqual(client.base_url, PRODUCTION_URL)
		with patch.dict(frappe.flags, {"live_test": True}):
			self.assertEqual(client.base_url, SANDBOX_URL)

	def test_a_transaction_is_read_from_its_data(self):
		client = self.client(answer(body={"data": {"orderId": 5, "status": 2}, "responseCode": 0}))
		self.assertEqual(client.get_transaction_by_session_id("8763_ab/c"), {"orderId": 5, "status": 2})
		self.assertEqual(self.przelewy24.urls, [PRODUCTION_URL + "transaction/by/sessionId/8763_ab%2Fc"])

	def test_a_transaction_przelewy24_does_not_know_is_none(self):
		client = self.client(answer(404, {"error": "Transaction not found", "responseCode": 0}))
		self.assertIsNone(client.get_transaction_by_session_id("8763_x"))
		self.assertEqual(len(self.przelewy24.requests), 1)

	def test_an_answer_without_the_transaction_is_an_error(self):
		for response in (answer(body={"responseCode": 0}), answer(body=[1]), answer(text="<html>")):
			with self.subTest(text=response.text):
				client = self.client(response)
				# The order's to review, not asked again
				self.assertRaises(UnexpectedAnswer, client.get_transaction_by_session_id, "8763_x")
				self.assertEqual(len(self.przelewy24.requests), 1)

	def test_refused_credentials_are_an_error_with_przelewy24s_reason(self):
		for status in (401, 403):
			with self.subTest(status=status):
				client = self.client(answer(status, {"error": "Incorrect authentication", "code": status}))
				# They stop a run: no order can be asked about
				with self.assertRaisesRegex(ProcessorUnavailable, "Incorrect authentication"):
					client.get_transaction_by_session_id("8763_x")
				self.assertEqual(len(self.przelewy24.requests), 1)

	def test_a_request_that_timed_out_is_left_for_the_next_run(self):
		client = self.client(answer(408, {"error": "Request Timeout"}))
		with self.assertRaisesRegex(Przelewy24Error, "408") as raised:
			client.get_transaction_by_session_id("8763_x")
		# Not sent again, as a timeout isn't, and not the order's
		self.assertEqual(len(self.przelewy24.requests), 1)
		self.assertNotIsInstance(raised.exception, ProcessorUnavailable | UnexpectedAnswer)

	def test_an_error_that_isnt_json_is_said_as_it_came(self):
		client = self.client(answer(400, text="Bad request, really"))
		with self.assertRaisesRegex(Przelewy24AnswerError, "400: Bad request, really"):
			client.get_transaction_by_session_id("8763_x")

	def test_any_other_refusal_is_the_orders_and_not_sent_again(self):
		for status in (400, 405, 409, 422):
			with self.subTest(status=status):
				client = self.client(answer(status, {"error": "No"}))
				self.assertRaises(Przelewy24AnswerError, client.get_transaction_by_session_id, "8763_x")
				self.assertEqual(len(self.przelewy24.requests), 1)

	def test_a_busy_or_failing_przelewy24_is_asked_again(self):
		client = self.client(answer(503, {}), answer(429, {}), answer(body={"data": {"status": 0}}))
		self.assertEqual(client.get_transaction_by_session_id("8763_x"), {"status": 0})
		self.assertEqual(len(self.przelewy24.requests), 3)
		self.assertEqual(self.sleep.call_count, 2)

	def test_a_przelewy24_that_keeps_failing_is_an_error_with_its_last_answer(self):
		for status in (429, 502):
			with self.subTest(status=status):
				client = self.client(answer(status, {"error": "Bad gateway"}))
				with self.assertRaisesRegex(Przelewy24Error, f"{status}: Bad gateway") as raised:
					client.get_transaction_by_session_id("8763_x")
				self.assertEqual(len(self.przelewy24.requests), 4)
				# Left for the next run, without stopping this one
				self.assertNotIsInstance(raised.exception, ProcessorUnavailable | UnexpectedAnswer)

	def test_a_connection_that_keeps_dropping_is_an_error(self):
		client = self.client(httpx.ConnectError("down"))
		with self.assertRaisesRegex(Przelewy24Error, "couldn't be reached: down") as raised:
			client.get_transaction_by_session_id("8763_x")
		self.assertNotIsInstance(raised.exception, ProcessorUnavailable | UnexpectedAnswer)
		self.assertEqual(len(self.przelewy24.requests), 4)

	def test_a_connection_dropped_once_is_made_again(self):
		client = self.client(
			httpx.RemoteProtocolError("Server disconnected"), answer(body={"data": {"status": 2}})
		)
		self.assertEqual(client.get_transaction_by_session_id("8763_x"), {"status": 2})
		self.assertEqual(len(self.przelewy24.requests), 2)

	def test_a_timeout_or_an_ssl_error_is_not_tried_again(self):
		for error in (httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow"), ssl_error()):
			with self.subTest(error=type(error).__name__):
				client = self.client(error)
				self.assertRaises(Przelewy24Error, client.get_transaction_by_session_id, "8763_x")
				self.assertEqual(len(self.przelewy24.requests), 1)

	def test_access(self):
		client = self.client(answer(body={"data": True, "error": ""}))
		self.assertTrue(client.test_access())
		self.assertEqual(self.przelewy24.urls, [PRODUCTION_URL + "testAccess"])
		client = self.client(answer(401, {"error": "Incorrect authentication"}))
		self.assertFalse(client.test_access())


class TestTheLogs(IntegrationTestCase):
	"""
	The Integration Requests a client keeps outside tests: what was asked and answered, never the report key
	"""

	def setUp(self):
		for patcher in (
			patch.object(frappe, "in_test", False),
			patch("polish_payments.przelewy24.client.sleep"),
		):
			patcher.start()
			self.addCleanup(patcher.stop)
		patcher = patch("polish_payments.przelewy24.client.deferred_insert")
		self.deferred_insert = patcher.start()
		self.addCleanup(patcher.stop)

	@property
	def logged(self) -> list[dict]:
		return [call.args[1][0] for call in self.deferred_insert.call_args_list]

	def test_failed_requests_are_kept_without_the_report_key(self):
		przelewy24 = FakePrzelewy24(answer(503, {"error": "busy"}), answer(body={"data": {"status": 0}}))
		client = Przelewy24Client("12345", "secret-key", transport=przelewy24.transport)
		client.get_transaction_by_session_id("8763_x", reference_name="SAL-ORD-1")
		(row,) = self.logged
		self.assertEqual(self.deferred_insert.call_args.args[0], "Integration Request")
		self.assertEqual(row["integration_request_service"], "Przelewy24")
		self.assertEqual(row["status"], "Failed")
		self.assertEqual(row["url"], PRODUCTION_URL + "transaction/by/sessionId/8763_x")
		self.assertRegex(row["request_description"], r"^GET transaction/by/sessionId/8763_x \(\d+\.\d\d s\)$")
		self.assertRegex(row["error"], r"^503 Service Unavailable\nSent again in \d+\.\d s$")
		self.assertEqual(row["output"], '{"error":"busy"}')
		self.assertEqual((row["reference_doctype"], row["reference_docname"]), ("Sales Order", "SAL-ORD-1"))
		self.assertNotIn("secret-key", frappe.as_json(self.logged))
		self.assertNotIn(b64encode(b"12345:secret-key").decode(), frappe.as_json(self.logged))

	def test_an_unknown_transaction_is_an_answer_not_a_failure(self):
		przelewy24 = FakePrzelewy24(answer(404, {"error": "Transaction not found"}))
		Przelewy24Client("1", "k", transport=przelewy24.transport).get_transaction_by_session_id("8763_x")
		(row,) = self.logged
		self.assertEqual(row["status"], "Completed")
		self.assertEqual(row["error"], "404 Not Found")

	def test_every_request_is_kept_while_log_all_requests_is_ticked(self):
		przelewy24 = FakePrzelewy24(answer(body={"data": True}))
		Przelewy24Client("1", "k", log_all_requests=True, transport=przelewy24.transport).test_access()
		(row,) = self.logged
		self.assertEqual(row["status"], "Completed")
		self.assertIsNone(row["error"])
		self.assertIsNone(row["reference_doctype"])

	def test_a_dropped_connection_is_kept_with_its_trace(self):
		przelewy24 = FakePrzelewy24(httpx.ReadTimeout("slow"))
		client = Przelewy24Client("1", "k", transport=przelewy24.transport)
		self.assertRaises(Przelewy24Error, client.test_access)
		(row,) = self.logged
		self.assertEqual(row["status"], "Failed")
		self.assertIn("ReadTimeout: slow", row["error"])
		self.assertIsNone(row["output"])


class TestClientFromSettings(IntegrationTestCase):
	def test_a_masked_report_key_is_read_from_the_stored_password(self):
		settings = frappe.get_doc("Przelewy24 Settings")
		settings.pos_id = "777"
		settings.report_key = "*****"
		przelewy24 = FakePrzelewy24()
		with patch.object(type(settings), "get_password", return_value="stored") as get_password:
			client = Przelewy24Client.from_settings(settings, transport=przelewy24.transport)
		get_password.assert_called_once()
		self.assertEqual(client.base_url, PRODUCTION_URL)
		client.test_access()
		self.assertEqual(przelewy24.requests[0].headers["Authorization"], basic_auth("777", "stored"))

	def test_a_report_key_typed_in_is_taken(self):
		settings = frappe.get_doc("Przelewy24 Settings")
		settings.pos_id = "777"
		settings.report_key = "typed"
		przelewy24 = FakePrzelewy24()
		Przelewy24Client.from_settings(settings, transport=przelewy24.transport).test_access()
		self.assertEqual(przelewy24.requests[0].headers["Authorization"], basic_auth("777", "typed"))


class TestTheGuard(IntegrationTestCase):
	"""
	A test never reaches Przelewy24's production; only a live test reaches its sandbox
	"""

	def test_a_test_that_forgot_to_mock_przelewy24_does_not_reach_it(self):
		client = Przelewy24Client("12345", "key")
		with patch.object(httpx.HTTPTransport, "handle_request") as network:
			self.assertRaisesRegex(Przelewy24Unavailable, "Tests must not call", client.test_access)
			# Production's, whatever the switch of the live tests says outside a test
			with patch.object(frappe, "in_test", False):
				self.assertEqual(client.base_url, PRODUCTION_URL)
				with patch.dict(frappe.flags, {"live_test": True}):
					self.assertEqual(client.base_url, PRODUCTION_URL)
		network.assert_not_called()

	def test_a_live_test_may_reach_the_sandbox_only(self):
		przelewy24 = FakePrzelewy24(answer(body={"data": True}))
		client = Przelewy24Client("12345", "key", transport=przelewy24.transport)
		with patch.dict(frappe.flags, {"live_test": True}):
			self.assertTrue(client.test_access())
		self.assertEqual(przelewy24.urls, [SANDBOX_URL + "testAccess"])

	def test_a_live_test_never_reaches_production(self):
		przelewy24 = FakePrzelewy24()
		client = Przelewy24Client("12345", "key", transport=przelewy24.transport)
		with (
			patch.dict(frappe.flags, {"live_test": True}),
			patch.object(Przelewy24Client, "base_url", PRODUCTION_URL),
		):
			self.assertRaisesRegex(Przelewy24Unavailable, "production", client.test_access)
		self.assertEqual(przelewy24.requests, [])

	def test_a_site_whose_integrations_are_off_calls_nothing(self):
		# A live test asks the sandbox only while the site's config says it may call real services
		client = Przelewy24Client("12345", "key")
		with (
			patch.dict(frappe.flags, {"live_test": True}),
			patch("woocommerce_conduit.integrations.get_switch_value", return_value=None),
			patch.object(httpx.HTTPTransport, "handle_request") as network,
		):
			self.assertRaisesRegex(Przelewy24Unavailable, "integrations_live", client.test_access)
		network.assert_not_called()

	def test_nor_outside_tests(self):
		client = Przelewy24Client("12345", "key")
		with (
			patch.object(frappe, "in_test", False),
			patch("woocommerce_conduit.integrations.get_switch_value", return_value=None),
			patch.object(httpx.HTTPTransport, "handle_request") as network,
		):
			self.assertRaisesRegex(Przelewy24Unavailable, "integrations_live", client.test_access)
		network.assert_not_called()

	def test_not_even_by_a_redirect(self):
		przelewy24 = FakePrzelewy24(answer(302, headers={"Location": PRODUCTION_URL + "testAccess"}))
		client = Przelewy24Client("12345", "key", transport=przelewy24.transport)
		with patch.dict(frappe.flags, {"live_test": True}):
			self.assertRaisesRegex(Przelewy24Unavailable, "production", client.test_access)
		self.assertEqual(przelewy24.urls, [SANDBOX_URL + "testAccess"])
