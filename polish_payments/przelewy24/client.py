"""
The client of Przelewy24's REST API (https://developers.przelewy24.pl/yaml/en_documentation_1.0.yaml), read
only: it asks what became of a transaction, and never charges, refunds or changes anything.

It takes Basic auth, the POS id and the panel's report key, through an httpx.Client of its own, whose way out
is Przelewy24Transport. A request that Przelewy24 turns away as busy (429), that fails (5xx) or whose
connection drops is sent again (`retries.get_retry_delay`). What still fails is raised as `read_json` says:
refused credentials or account stop a run, a busy, failing or unreachable Przelewy24 skips the order for this
run, and any other refusal, or an odd answer, is an unexpected answer. Failed requests, and all of them while
the settings' Log All Requests is ticked, are kept as Integration Requests (service "Przelewy24"), written with
`frappe.deferred_insert`, so a rolled-back job keeps its log (Frappe saves them every 15 minutes). The report
key, sent in the Authorization header, is never kept in them.

It calls out only while the site's config has `integrations_live` on (`live.py`): a restored or copied site
never does. It always asks Przelewy24's production, and nothing (a setting, the site's config, a flag) turns
that off: the sandbox is asked only by the live tests (`polish_payments/tests/live`), under
`frappe.flags.live_test`. Other tests give the client an httpx.MockTransport, and a request of a client without
one is refused, as is production under a live test.
"""

import traceback
from itertools import count
from time import monotonic, sleep
from typing import Self
from urllib.parse import quote

import frappe
import httpx
from frappe import _
from frappe.deferred_insert import deferred_insert
from frappe.utils import cstr
from frappe.utils.caching import request_cache
from woocommerce_conduit.integrations import integrations_live

from polish_payments.live import get_off_message
from polish_payments.processors import ProcessorError, ProcessorUnavailable, UnexpectedAnswer
from polish_payments.retries import get_retry_delay

SERVICE = "Przelewy24"
SETTINGS = "Przelewy24 Settings"
PRODUCTION_URL = "https://secure.przelewy24.pl/api/v1/"
SANDBOX_URL = "https://sandbox.przelewy24.pl/api/v1/"
# Seconds Przelewy24 has to answer
TIMEOUT = 30
# The most of an answer an Integration Request keeps
LOGGED_RESPONSE_LENGTH = 64 * 1024
# The request extension that carries the document a request is about, for its Integration Request
REFERENCE = "polish_payments.reference"


class Przelewy24Error(ProcessorError):
	"""
	Przelewy24 couldn't be asked: it couldn't be reached, or was busy (429) or failing (5xx) after the retries
	"""


class Przelewy24Unavailable(Przelewy24Error, ProcessorUnavailable):
	"""
	Przelewy24 can't be asked at all: it refuses the credentials or the account (401, 403), or the site or test
	may not call it
	"""


class Przelewy24AnswerError(Przelewy24Error, UnexpectedAnswer):
	"""
	Przelewy24 refused the request (a 4xx but 401, 403, 404, 408 and 429), or didn't answer as its API says it
	does
	"""


class Przelewy24Client:
	def __init__(
		self,
		pos_id: str,
		report_key: str,
		log_all_requests: bool = False,
		transport: httpx.BaseTransport | None = None,
	):
		"""
		`transport` stands in for the network: tests give an httpx.MockTransport
		"""
		self.log_all_requests = bool(log_all_requests)
		self.http = httpx.Client(
			auth=(cstr(pos_id).strip(), cstr(report_key).strip()),
			headers={"Accept": "application/json"},
			timeout=TIMEOUT,
			follow_redirects=True,
			transport=Przelewy24Transport(self, transport),
		)

	@classmethod
	def from_settings(cls, settings=None, transport: httpx.BaseTransport | None = None) -> Self:
		"""
		A client with the credentials of Przelewy24 Settings, or of the form's unsaved copy
		"""
		settings = settings or frappe.get_doc(SETTINGS)
		report_key = settings.report_key
		# The form sends a stored password masked
		if not report_key or set(report_key) == {"*"}:
			report_key = settings.get_password("report_key", raise_exception=False)
		return cls(settings.pos_id, report_key or "", settings.log_all_requests, transport)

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
			raise Przelewy24AnswerError(
				_("Przelewy24 answered without the transaction: {0}").format(response.text[:500])
			)
		return data

	def read_json(self, response: httpx.Response):
		"""
		The answer's JSON. An error is said as Przelewy24 says it: refused credentials or account (401, 403) as
		unavailable, a request that timed out (408) or a busy (429) or failing (5xx) Przelewy24, still so after the
		retries, as an error that may pass, and any other refusal, or an answer that isn't JSON, as an unexpected
		answer.
		"""
		if response.is_error:
			message = _("Przelewy24 answered {0}: {1}").format(response.status_code, describe_error(response))
			if response.status_code in (401, 403):
				raise Przelewy24Unavailable(message)
			if response.status_code in (408, 429) or response.status_code >= 500:
				raise Przelewy24Error(message)
			raise Przelewy24AnswerError(message)
		try:
			return response.json()
		except ValueError:
			raise Przelewy24AnswerError(
				_("Przelewy24 answered something that isn't JSON: {0}").format(response.text[:500])
			)

	def get(
		self, path: str, reference_doctype: str | None = None, reference_name: str | None = None
	) -> httpx.Response:
		"""
		Przelewy24's answer to a GET of the path, sent again while it is busy or failing
		"""
		try:
			return self.http.get(
				self.base_url + path, extensions={REFERENCE: (reference_doctype, reference_name)}
			)
		except httpx.HTTPError as error:
			raise Przelewy24Error(_("Przelewy24 couldn't be reached: {0}").format(str(error))) from error


class Przelewy24Transport(httpx.BaseTransport):
	"""
	The way out to Przelewy24: refuses a test that didn't mock it, and any call while the site's
	`integrations_live` is off, sends a request again while `get_retry_delay` says so, and keeps requests as
	Integration Requests
	"""

	def __init__(self, client: Przelewy24Client, transport: httpx.BaseTransport | None = None):
		self.client = client
		self.mocked = transport is not None
		self.transport = transport or httpx.HTTPTransport()

	def handle_request(self, request: httpx.Request) -> httpx.Response:
		url = str(request.url)
		# Tests mock Przelewy24: one that forgot to must not reach it. Live tests (tests/live) may reach its
		# sandbox, never production
		if frappe.in_test and frappe.flags.live_test:
			if not url.startswith(SANDBOX_URL):
				raise Przelewy24Unavailable(f"Live tests must not call Przelewy24's production: {url}")
		elif frappe.in_test and not self.mocked:
			raise Przelewy24Unavailable(f"Tests must not call Przelewy24: {url}")
		# A restored or copied site never calls a real service: only one whose config says so
		if not self.mocked and not integrations_live():
			raise Przelewy24Unavailable(get_off_message(SERVICE))
		started = monotonic()
		for attempt in count():
			sent = monotonic()
			try:
				response = self.transport.handle_request(request)
				response.read()
			except httpx.TransportError as error:
				retry_in = get_retry_delay(request.method, attempt, started, error=error)
				self.log(request, error=traceback.format_exc(), retry_in=retry_in)
				if retry_in is None:
					raise
			else:
				retry_in = get_retry_delay(request.method, attempt, started, response=response)
				if self.client.log_all_requests or response.is_error:
					self.log(request, response, retry_in=retry_in, elapsed=monotonic() - sent)
				if retry_in is None:
					return response
				response.close()
			sleep(retry_in)
		raise AssertionError("unreachable")

	def close(self) -> None:
		self.transport.close()

	def log(
		self,
		request: httpx.Request,
		response: httpx.Response | None = None,
		error: str | None = None,
		retry_in: float | None = None,
		elapsed: float | None = None,
	) -> None:
		"""
		Keep a request as an Integration Request, without its headers, which hold the report key. A transaction
		Przelewy24 doesn't know (404) is an answer, not a failure.
		"""
		if frappe.in_test:
			return
		url = str(request.url)
		failed = bool(error) or (response is not None and response.is_error and response.status_code != 404)
		if response is not None and response.is_error and not error:
			error = f"{response.status_code} {response.reason_phrase or ''}".strip()
		if retry_in is not None:
			error = f"{error}\nSent again in {retry_in:.1f} s"
		took = f" ({elapsed:.2f} s)" if elapsed is not None else ""
		description = f"{request.method} {url.removeprefix(self.client.base_url)}{took}"
		reference_doctype, reference_name = request.extensions.get(REFERENCE) or (None, None)
		deferred_insert(
			"Integration Request",
			[
				{
					"integration_request_service": SERVICE,
					"request_description": description[:140],
					"url": url,
					"output": response.text[:LOGGED_RESPONSE_LENGTH] if response is not None else None,
					"error": error,
					"status": "Failed" if failed else "Completed",
					"reference_doctype": reference_doctype,
					"reference_docname": reference_name,
				}
			],
		)


def describe_error(response: httpx.Response) -> str:
	"""
	The error Przelewy24 gives in its answer, else the answer
	"""
	try:
		body = response.json()
	except ValueError:
		return response.text[:500] or response.reason_phrase or ""
	if isinstance(body, dict) and body.get("error"):
		return cstr(body["error"])[:500]
	return response.text[:500]


@request_cache
def get_client() -> Przelewy24Client:
	"""
	The client of the saved settings, once per request or job
	"""
	return Przelewy24Client.from_settings()
