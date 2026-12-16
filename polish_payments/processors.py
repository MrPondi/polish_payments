"""
The payment processors whose API says whether an order is paid. Each is a package of its own (`przelewy24/`),
with a client and a `check(sales_order, wc_order)` that gives a CheckResult, and a Single settings doctype
with `enabled` and its `mode_of_payment`, whose account for the company is its clearing account. Picking the
orders, the registry of transaction ids, booking and the Payment Confirmations are shared
(`tasks/check_payments.py`).

A processor is added by adding it to PROCESSORS.
"""

from dataclasses import dataclass, field
from datetime import datetime

import frappe

# What a processor says about an order, and so the status of its Payment Confirmation
PAID = "Paid"
WAITING = "Waiting"
REFUSED = "Refused"
NEEDS_REVIEW = "Needs Review"


class ProcessorError(Exception):
	"""
	A processor couldn't be asked about an order: it couldn't be reached, or was busy or failing, after the
	client's retries. It says nothing about the order, so nothing is recorded for it, and the order is asked
	again the next run.
	"""


class ProcessorUnavailable(ProcessorError):
	"""
	The processor can't be asked at all: it refuses the credentials or the account (401, 403), or the site may not
	call it. A run asks it nothing more.
	"""


class UnexpectedAnswer(ProcessorError):
	"""
	The processor refused the request about one order (a 4xx but 401, 403, 404, 408 and 429), or answered it as
	its API doesn't say. It may be the order's, or a fault of the processor's own that every order gets: the
	hourly check parks the order (Needs Review, not asked again until a person marks it dealt with) only when
	the processor answered another order normally in the same run, and otherwise asks again the next run.
	"""


@dataclass(frozen=True)
class Processor:
	# Its name, as Payment Confirmations and Integration Requests name it
	name: str
	settings_doctype: str
	# The Mode of Payment the app makes for it, which its settings are preset to
	default_mode_of_payment: str
	# The name of its clearing account, made in each company of a shop
	account_name: str
	# The dotted path of its check(sales_order, wc_order) -> CheckResult
	check_method: str
	# The keys of the WooCommerce order's meta that its check reads
	meta_keys: tuple[str, ...] = ()
	# The ids of the shop gateways that are usually its, which Add Missing Payment Methods maps to it
	gateways: tuple[str, ...] = ()

	def get_mode_of_payment(self) -> str | None:
		return frappe.db.get_single_value(self.settings_doctype, "mode_of_payment") or None

	def is_enabled(self) -> bool:
		return bool(frappe.db.get_single_value(self.settings_doctype, "enabled"))

	def check(self, sales_order, wc_order) -> "CheckResult":
		return frappe.get_attr(self.check_method)(sales_order, wc_order)


@dataclass
class CheckResult:
	"""
	What a processor said about an order: PAID (with the amount, its currency, when it was paid and the
	transaction's id), WAITING, REFUSED or NEEDS_REVIEW, with its own status and a message for a person, and
	what the processor kept of the payment (its fee, in the payment's currency), when it says, and whether it
	says the payment was given back to the customer (`refunded`), which the daily sweep flags on a payment booked,
	whether it refused the request about the order, or answered it oddly (`request_failed`), and whether it gave
	an answer its API documents (`answered`)
	"""

	status: str
	processor_status: str = ""
	message: str = ""
	external_id: str | None = None
	amount: float | None = None
	currency: str | None = None
	paid_at: datetime | None = None
	fee: float | None = None
	refunded: bool = False
	# The processor refused the request about the order, or answered it oddly (UnexpectedAnswer)
	request_failed: bool = False
	# The processor answered as its API documents (a status it knows, or a transaction it doesn't know): the
	# sign it works, which the hourly check needs before it parks an order whose request failed
	answered: bool = False
	details: dict = field(default_factory=dict)


PROCESSORS: tuple[Processor, ...] = (
	Processor(
		name="Przelewy24",
		settings_doctype="Przelewy24 Settings",
		default_mode_of_payment="Przelewy24",
		account_name="Przelewy24",
		check_method="polish_payments.przelewy24.check.check",
		meta_keys=("_p24_order_session_id", "_p24_order_id"),
		gateways=("przelewy24",),
	),
)


def get_processor(name: str) -> Processor:
	return next(processor for processor in PROCESSORS if processor.name == name)


def get_enabled_processors() -> dict[str, Processor]:
	"""
	The enabled processors that have a Mode of Payment, by it
	"""
	return {
		mode_of_payment: processor
		for processor in PROCESSORS
		if processor.is_enabled() and (mode_of_payment := processor.get_mode_of_payment())
	}
