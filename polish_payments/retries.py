"""
When a request to a provider is sent again: woocommerce_conduit's rule (`get_retry_delay`: how often, how long,
within what time), which reads requests' errors, for this app's clients, which are httpx's.
"""

import ssl

import httpx
from requests.exceptions import ConnectionError as RequestsConnectionError
from woocommerce_conduit.woocommerce.woocommerce_api import get_retry_delay as get_conduit_retry_delay


def get_retry_delay(
	method: str,
	attempt: int,
	started: float,
	response: httpx.Response | None = None,
	error: Exception | None = None,
) -> float | None:
	"""
	How many seconds to wait before sending a request again, or None to keep what it got
	"""
	if is_dropped_connection(error):
		error = RequestsConnectionError(str(error))
	return get_conduit_retry_delay(method, attempt, started, response=response, error=error)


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
