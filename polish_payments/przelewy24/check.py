"""
Whether Przelewy24 was paid for an order, read from `transaction/by/sessionId`.

The shop's Przelewy24 plugin keeps the `sessionId` it registered the transaction with in the order's meta
(`_p24_order_session_id`), and Przelewy24's `orderId` once it is paid (`_p24_order_id`). The transaction's
`status` is 0 no payment, 1 advance payment, 2 paid, 3 returned.

No real answer of that call had been read when this was written, so it is read defensively: Paid only for
status 2 with an `orderId`, an `amount` in grosze equal to the order's total, the order's currency and a
`dateOfTransaction` that reads as a date. Anything else that isn't status 0 is Needs Review, never booked.
What Przelewy24 kept of the payment, its `fee` (a string, in grosze), is kept as the confirmation's fee.
ROADMAP.md (phase 3, Przelewy24's open questions) lists what is still to check against the real API.
"""

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from frappe import _
from frappe.utils import cstr, get_system_timezone, now_datetime

from polish_payments.processors import NEEDS_REVIEW, PAID, WAITING, CheckResult
from polish_payments.przelewy24.client import get_client

SESSION_ID_KEY = "_p24_order_session_id"
ORDER_ID_KEY = "_p24_order_id"

STATUS_NO_PAYMENT = 0
STATUS_ADVANCE_PAYMENT = 1
STATUS_PAID = 2
STATUS_RETURNED = 3
STATUS_NAMES = {
	STATUS_NO_PAYMENT: "0 no payment",
	STATUS_ADVANCE_PAYMENT: "1 advance payment",
	STATUS_PAID: "2 paid",
	STATUS_RETURNED: "3 returned",
}
# Przelewy24 is Polish: a date it gives without a time zone is taken as Poland's time
PRZELEWY24_TIMEZONE = ZoneInfo("Europe/Warsaw")
# How Przelewy24 writes its dates (`date`, `dateOfTransaction`), by their number of digits
COMPACT_DATE_FORMATS = {12: "%Y%m%d%H%M", 14: "%Y%m%d%H%M%S"}
# What of the transaction a Payment Confirmation keeps, for a person to read. Not the customer's data.
KEPT_FIELDS = (
	"orderId",
	"sessionId",
	"status",
	"amount",
	"currency",
	"date",
	"dateOfTransaction",
	"batchId",
	"fee",
	"paymentMethod",
)


def check(sales_order, wc_order) -> CheckResult:
	"""
	What Przelewy24 says about the order of a Sales Order
	"""
	meta = get_meta(wc_order)
	session_id = cstr(meta.get(SESSION_ID_KEY)).strip()
	if not session_id:
		return CheckResult(
			NEEDS_REVIEW,
			message=_("The WooCommerce order has no Przelewy24 session id ({0})").format(SESSION_ID_KEY),
		)
	transaction = get_client().get_transaction_by_session_id(session_id, reference_name=sales_order.name)
	if transaction is None:
		return CheckResult(
			NEEDS_REVIEW,
			processor_status="not found",
			message=_("Przelewy24 doesn't know the transaction of session {0}").format(session_id),
			answered=True,
		)
	return read_transaction(transaction, session_id, wc_order, meta)


def read_transaction(transaction: dict, session_id: str, wc_order, meta: dict) -> CheckResult:
	order_id = parse_whole_number(transaction.get("orderId"))
	status = parse_whole_number(transaction.get("status"))
	result = CheckResult(
		WAITING,
		processor_status=STATUS_NAMES.get(status, cstr(transaction.get("status"))),
		external_id=cstr(order_id) if order_id else None,
		fee=parse_fee(transaction.get("fee")),
		details={key: transaction.get(key) for key in KEPT_FIELDS if key in transaction},
		# A status Przelewy24 documents: it works, whatever this order's answer says
		answered=status in STATUS_NAMES,
	)

	def needs_review(message: str) -> CheckResult:
		result.status = NEEDS_REVIEW
		result.message = message
		return result

	answered_session = cstr(transaction.get("sessionId")).strip()
	if answered_session and answered_session != session_id:
		return needs_review(
			_("Przelewy24 answered for session {0} when asked for {1}").format(answered_session, session_id)
		)
	if status == STATUS_NO_PAYMENT:
		result.message = _("Not paid yet")
		return result
	if status == STATUS_ADVANCE_PAYMENT:
		return needs_review(_("Przelewy24 has an advance payment (status 1), not the payment"))
	if status == STATUS_RETURNED:
		result.refunded = True
		return needs_review(_("Przelewy24 says the payment was returned (status 3)"))
	if status != STATUS_PAID:
		return needs_review(
			_("Przelewy24 gave a status it doesn't document: {0}").format(transaction.get("status"))
		)

	if not order_id:
		return needs_review(_("Przelewy24 says it is paid, but gives no orderId"))
	plugin_order_id = cstr(meta.get(ORDER_ID_KEY)).strip()
	if plugin_order_id and plugin_order_id != cstr(order_id):
		return needs_review(
			_("Przelewy24's orderId {0} isn't the one the shop's plugin keeps on the order ({1})").format(
				order_id, plugin_order_id
			)
		)

	amount = parse_whole_number(transaction.get("amount"))
	total = to_grosze(wc_order.get("total"))
	currency = cstr(transaction.get("currency")).strip().upper()
	order_currency = cstr(wc_order.get("currency")).strip().upper()
	if amount is None or amount <= 0:
		return needs_review(
			_("Przelewy24 gave an amount that isn't in grosze: {0}").format(transaction.get("amount"))
		)
	if total is None:
		return needs_review(
			_("The WooCommerce order's total can't be read: {0}").format(wc_order.get("total"))
		)
	if not currency or currency != order_currency:
		return needs_review(
			_("Przelewy24's currency {0} isn't the order's {1}").format(
				currency or "-", order_currency or "-"
			)
		)
	if amount != total:
		return needs_review(
			_("Przelewy24's amount {0} isn't the order's total {1}").format(
				format_grosze(amount), format_grosze(total)
			)
		)

	paid_at = parse_transaction_date(transaction.get("dateOfTransaction"))
	if not paid_at:
		return needs_review(
			_("Przelewy24's dateOfTransaction can't be read as a date: {0}").format(
				transaction.get("dateOfTransaction")
			)
		)
	if paid_at > now_datetime():
		return needs_review(_("Przelewy24's dateOfTransaction is in the future: {0}").format(paid_at))

	result.status = PAID
	result.amount = amount / 100
	result.currency = currency
	result.paid_at = paid_at
	result.message = _("Paid")
	return result


def get_meta(wc_order) -> dict:
	"""
	The order's meta as key -> value, from the JSON conduit keeps it in, or a list
	"""
	meta = wc_order.get("meta_data")
	if isinstance(meta, str):
		try:
			meta = json.loads(meta or "[]")
		except ValueError:
			return {}
	if not isinstance(meta, list):
		return {}
	return {row.get("key"): row.get("value") for row in meta if isinstance(row, dict)}


def parse_whole_number(value) -> int | None:
	"""
	A whole number as Przelewy24 gives it, or None: not a bool, a fraction or anything else
	"""
	if isinstance(value, bool):
		return None
	if isinstance(value, int):
		return value
	if isinstance(value, float):
		return int(value) if value.is_integer() else None
	text = cstr(value).strip()
	if text.isdigit():
		return int(text)
	return None


def parse_fee(value) -> float | None:
	"""
	What Przelewy24 kept of a payment, its `fee` in grosze (a string in its answers), in złoty; None when it
	gives none, or none that reads as grosze
	"""
	fee = parse_whole_number(value)
	return fee / 100 if fee else None


def to_grosze(value) -> int | None:
	"""
	An amount in złoty, as WooCommerce gives it, in grosze; None unless it is a whole number of grosze
	"""
	try:
		amount = Decimal(cstr(value).strip()) * 100
	except InvalidOperation:
		return None
	if not amount.is_finite() or amount != amount.to_integral_value():
		return None
	return int(amount)


def format_grosze(amount: int) -> str:
	return f"{Decimal(amount) / 100:.2f}"


def parse_transaction_date(value) -> datetime | None:
	"""
	When Przelewy24 says the transaction was paid, in the system's time zone, without one. Przelewy24 writes it
	as digits, `YYYYMMDDHHMM` (`202611302227`), in Poland's time: its real answers give the minute the shop's
	order shows as paid. An ISO 8601 date and time is read too; one with an offset is converted, one without is
	taken as Poland's time. Anything else is None.
	"""
	text = cstr(value).strip()
	if not text:
		return None
	try:
		if text.isdigit():
			moment = datetime.strptime(text, COMPACT_DATE_FORMATS[len(text)])
		else:
			moment = datetime.fromisoformat(text)
	except (KeyError, ValueError):
		return None
	if moment.tzinfo is None:
		moment = moment.replace(tzinfo=PRZELEWY24_TIMEZONE)
	return moment.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)
