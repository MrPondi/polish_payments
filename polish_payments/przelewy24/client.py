"""
The client of Przelewy24's REST API (https://developers.przelewy24.pl/yaml/en_documentation_1.0.yaml), read
only: it asks what became of a transaction, and never charges, refunds or changes anything.

It takes Basic auth, the POS id and the panel's report key. A request that Przelewy24 turns away as busy (429),
that fails (5xx) or whose connection drops is sent again, as conduit's WooCommerce client does
(`get_retry_delay`). Failed requests, and all of them while the settings' Log All Requests is ticked, are kept
as Integration Requests (service "Przelewy24"), written with `frappe.deferred_insert`, so a rolled-back job
keeps its log.

It always asks Przelewy24's production, and nothing (a setting, the site's config, a flag) turns that off: the
sandbox is asked only by the live tests (`polish_payments/tests/live`), under `frappe.flags.live_test`. Other
tests mock Przelewy24, and a request one forgot to mock is refused, as is production under a live test.
"""

import traceback
from itertools import count
from time import monotonic, sleep
from typing import Self
from urllib.parse import quote

import frappe
import requests
from frappe import _
from frappe.deferred_insert import deferred_insert
from frappe.utils import cstr
from frappe.utils.caching import request_cache
from woocommerce_conduit.woocommerce.woocommerce_api import get_retry_delay

from polish_payments.processors import ProcessorError

SERVICE = "Przelewy24"
SETTINGS = "Przelewy24 Settings"
PRODUCTION_URL = "https://secure.przelewy24.pl/api/v1/"
SANDBOX_URL = "https://sandbox.przelewy24.pl/api/v1/"
# Seconds Przelewy24 has to answer
TIMEOUT = 30
# The most of an answer an Integration Request keeps
LOGGED_RESPONSE_LENGTH = 64 * 1024


class Przelewy24Error(ProcessorError):
	"""
	Przelewy24 couldn't be asked, or didn't answer as its API says it does
	"""


class Przelewy24Client:
	def __init__(self, pos_id: str, report_key: str, log_all_requests: bool = False):
		self.log_all_requests = bool(log_all_requests)
		self.session = requests.Session()
		self.session.auth = (cstr(pos_id).strip(), cstr(report_key).strip())
		self.session.headers["Accept"] = "application/json"

	@classmethod
	def from_settings(cls, settings=None) -> Self:
		"""
		A client with the credentials of Przelewy24 Settings, or of the form's unsaved copy
		"""
		settings = settings or frappe.get_doc(SETTINGS)
		report_key = settings.report_key
		# The form sends a stored password masked
		if not report_key or set(report_key) == {"*"}:
			report_key = settings.get_password("report_key", raise_exception=False)
		return cls(settings.pos_id, report_key or "", settings.log_all_requests)

	@property
	def base_url(self) -> str:
		"""
		Production, always: the sandbox only under a live test, which is never Frappe's own work
		"""
		if frappe.in_test and frappe.flags.live_test:
			return SANDBOX_URL
		return PRODUCTION_URL

	def test_access(self) -> bool:
		"""
		Whether Przelewy24 takes the credentials
		"""
		response = self.get("testAccess")
		if response.status_code == 401:
			return False
		body = self.read_json(response)
		return isinstance(body, dict) and body.get("data") is True

	def get_transaction_by_session_id(
		self, session_id: str, reference_name: str | None = None
	) -> dict | None:
		"""
		The transaction the shop registered with this sessionId, as Przelewy24 describes it, or None when
		Przelewy24 doesn't know it
		"""
		response = self.get(
			f"transaction/by/sessionId/{quote(session_id, safe='')}",
			reference_doctype="Sales Order" if reference_name else None,
			reference_name=reference_name,
		)
		if response.status_code == 404:
			return None
		body = self.read_json(response)
		data = body.get("data") if isinstance(body, dict) else None
		if not isinstance(data, dict):
			raise Przelewy24Error(
				_("Przelewy24 answered without the transaction: {0}").format(response.text[:500])
			)
		return data

	def read_json(self, response: requests.Response):
		if not response.ok:
			raise Przelewy24Error(
				_("Przelewy24 answered {0}: {1}").format(response.status_code, describe_error(response))
			)
		try:
			return response.json()
		except ValueError:
			raise Przelewy24Error(
				_("Przelewy24 answered something that isn't JSON: {0}").format(response.text[:500])
			)

	def get(
		self, path: str, reference_doctype: str | None = None, reference_name: str | None = None
	) -> requests.Response:
		url = self.base_url + path
		# Tests mock Przelewy24: one that forgot to must not reach it. Live tests (tests/live) may reach its
		# sandbox, never production
		if frappe.in_test and frappe.flags.live_test:
			if not url.startswith(SANDBOX_URL):
				raise Przelewy24Error(f"Live tests must not call Przelewy24's production: {url}")
		elif frappe.in_test and getattr(self.session.get, "__func__", None) is requests.Session.get:
			raise Przelewy24Error(f"Tests must not call Przelewy24: {url}")
		started = monotonic()
		for attempt in count():
			try:
				response = self.session.get(url, timeout=TIMEOUT)
			except requests.RequestException as error:
				retry_in = get_retry_delay("GET", attempt, started, error=error)
				self.log_request(
					url,
					error=traceback.format_exc(),
					retry_in=retry_in,
					reference=(reference_doctype, reference_name),
				)
				if retry_in is None:
					raise Przelewy24Error(_("Przelewy24 couldn't be reached: {0}").format(error)) from error
			else:
				retry_in = get_retry_delay("GET", attempt, started, response=response)
				if self.log_all_requests or not response.ok:
					self.log_request(
						url,
						response=response,
						retry_in=retry_in,
						reference=(reference_doctype, reference_name),
					)
				if retry_in is None:
					return response
			sleep(retry_in)
		raise AssertionError("unreachable")

	def log_request(
		self,
		url: str,
		response: requests.Response | None = None,
		error: str | None = None,
		retry_in: float | None = None,
		reference: tuple[str | None, str | None] = (None, None),
	) -> None:
		"""
		Keep a request as an Integration Request. A transaction Przelewy24 doesn't know (404) is an answer, not
		a failure.
		"""
		if frappe.in_test:
			return
		failed = bool(error) or (response is not None and not response.ok and response.status_code != 404)
		if response is not None and not response.ok and not error:
			error = f"{response.status_code} {response.reason or ''}".strip()
		if retry_in is not None:
			error = f"{error}\nSent again in {retry_in:.1f} s"
		elapsed = f" ({response.elapsed.total_seconds():.2f} s)" if response is not None else ""
		deferred_insert(
			"Integration Request",
			[
				{
					"integration_request_service": SERVICE,
					"request_description": f"GET {url.removeprefix(self.base_url)}{elapsed}"[:140],
					"url": url,
					"output": response.text[:LOGGED_RESPONSE_LENGTH] if response is not None else None,
					"error": error,
					"status": "Failed" if failed else "Completed",
					"reference_doctype": reference[0],
					"reference_docname": reference[1],
				}
			],
		)


def describe_error(response: requests.Response) -> str:
	"""
	The error Przelewy24 gives in its answer, else the answer
	"""
	try:
		body = response.json()
	except ValueError:
		return response.text[:500] or response.reason or ""
	if isinstance(body, dict) and body.get("error"):
		return cstr(body["error"])[:500]
	return response.text[:500]


@request_cache
def get_client() -> Przelewy24Client:
	"""
	The client of the saved settings, once per request or job
	"""
	return Przelewy24Client.from_settings()
