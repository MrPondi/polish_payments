from time import monotonic
from unittest.mock import patch

import frappe
import httpx
from frappe.tests import IntegrationTestCase
from woocommerce_conduit.woocommerce.woocommerce_api import MAX_RETRIES, RETRY_TIME_LIMIT

from polish_payments.przelewy24.test_client import ssl_error
from polish_payments.retries import get_retry_delay


def answer(status_code: int, retry_after: str | None = None) -> httpx.Response:
	return httpx.Response(status_code, headers={"Retry-After": retry_after} if retry_after else None)


class TestRetryDelay(IntegrationTestCase):
	def delay(self, method="GET", attempt=0, started=None, **kwargs):
		return get_retry_delay(method, attempt, monotonic() if started is None else started, **kwargs)

	def test_a_busy_or_failing_answer_is_asked_again_after_a_while(self):
		for status_code in (429, 500, 502, 503, 504):
			with self.subTest(status_code=status_code):
				self.assertTrue(1 <= self.delay(response=answer(status_code)) <= 1.5)
		self.assertTrue(4 <= self.delay(attempt=2, response=answer(503)) <= 6)

	def test_other_answers_are_kept(self):
		for status_code in (200, 301, 400, 401, 404):
			with self.subTest(status_code=status_code):
				self.assertIsNone(self.delay(response=answer(status_code)))

	def test_it_gives_up_after_its_retries_or_its_time(self):
		self.assertIsNone(self.delay(attempt=MAX_RETRIES, response=answer(503)))
		self.assertIsNone(self.delay(started=monotonic() - RETRY_TIME_LIMIT, response=answer(503)))

	def test_retry_after_is_waited_for_unless_too_long(self):
		self.assertEqual(self.delay(response=answer(429, "30")), 30)
		self.assertIsNone(self.delay(response=answer(429, str(RETRY_TIME_LIMIT + 1))))
		with patch.object(frappe, "request", True):
			self.assertIsNone(self.delay(response=answer(429, "30")))

	def test_a_post_is_sent_again_only_when_turned_away(self):
		self.assertIsNotNone(self.delay("POST", response=answer(429)))
		self.assertIsNone(self.delay("POST", response=answer(503)))
		self.assertIsNone(self.delay("POST", error=httpx.ConnectError("down")))

	def test_a_dropped_connection_is_made_again(self):
		for error in (
			httpx.ConnectError("refused"),
			httpx.ReadError("reset"),
			httpx.WriteError("broken pipe"),
			httpx.RemoteProtocolError("Server disconnected"),
			httpx.ProxyError("proxy"),
		):
			with self.subTest(error=type(error).__name__):
				self.assertIsNotNone(self.delay(error=error))

	def test_a_timeout_an_ssl_error_or_another_failure_is_not(self):
		for error in (
			httpx.ReadTimeout("slow"),
			httpx.ConnectTimeout("slow"),
			httpx.PoolTimeout("busy"),
			ssl_error(),
			httpx.UnsupportedProtocol("ftp"),
			httpx.TooManyRedirects("loop"),
			ValueError("not an HTTP error"),
			None,
		):
			with self.subTest(error=type(error).__name__):
				self.assertIsNone(self.delay(error=error))
