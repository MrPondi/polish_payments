"""
When a request to a provider is sent again: the app's own copy of woocommerce_conduit's `get_retry_delay`, for
httpx's errors, as conduit's client stays on requests (its `woocommerce` library is built on it). Keep the two
alike: what one sends again, the other does.
"""

import random
import ssl
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic

import frappe
import httpx
from frappe.utils import cstr

# How often a request is sent again, at most
MAX_RETRIES = 3
# Seconds within which the next try must start, counted from the first: in a job, and while a person waits
RETRY_TIME_LIMIT = 120
RETRY_TIME_LIMIT_IN_REQUEST = 10


def get_retry_delay(
	method: str,
	attempt: int,
	started: float,
	response: httpx.Response | None = None,
	error: Exception | None = None,
	idempotent: bool = False,
) -> float | None:
	"""
	How many seconds to wait before sending a request again, or None to keep what it got.

	A request is sent again when the provider turned it away as busy (429), failed (5xx), or the connection
	dropped. It waits 1, 2 and 4 seconds, a little longer at random so that parallel jobs don't come back
	together, or the Retry-After the provider asks for when that is longer. It does so at most MAX_RETRIES
	times, and only while the next try starts within the time limit, which counts the slow failed tries too.

	A POST is only sent again after a 429, which turns a request away before it is handled: after a 5xx or a
	dropped connection the provider may have acted on it already. An `idempotent` POST, one that only reads or
	sets values, is sent again like a GET. A timeout isn't retried, as the provider has had its time to answer,
	and neither is an SSL error, which another try doesn't mend.
	"""
	if attempt >= MAX_RETRIES:
		return None
	may_act = method == "POST" and not idempotent
	retry_after = None
	if response is not None:
		if response.status_code != 429 and (response.status_code < 500 or may_act):
			return None
		retry_after = parse_retry_after(response.headers.get("Retry-After"))
	elif may_act or not is_dropped_connection(error):
		return None

	delay = max(2**attempt * random.uniform(1, 1.5), retry_after or 0)
	time_limit = RETRY_TIME_LIMIT_IN_REQUEST if frappe.request else RETRY_TIME_LIMIT
	if monotonic() - started + delay > time_limit:
		return None
	return delay


def is_dropped_connection(error: Exception | None) -> bool:
	"""
	Whether a request failed because the connection couldn't be made or dropped: what requests calls a
	ConnectionError, without its timeouts and SSL errors
	"""
	if not isinstance(error, httpx.NetworkError | httpx.RemoteProtocolError | httpx.ProxyError):
		return False
	# httpx says an SSL error as a ConnectError, caused by ssl's own
	cause, seen = error, set()
	while cause is not None and id(cause) not in seen:
		if isinstance(cause, ssl.SSLError):
			return False
		seen.add(id(cause))
		cause = cause.__cause__ or cause.__context__
	return True


def parse_retry_after(value) -> float | None:
	"""
	The seconds a Retry-After header asks to wait. It gives them as a number, or as the date to wait for.
	"""
	value = cstr(value).strip()
	if value.isdigit():
		return float(value)
	try:
		date = parsedate_to_datetime(value)
	except ValueError:
		return None
	if date.tzinfo is None:
		date = date.replace(tzinfo=UTC)
	return max(0.0, (date - datetime.now(UTC)).total_seconds())
