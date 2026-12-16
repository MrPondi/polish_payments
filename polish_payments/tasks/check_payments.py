"""
Asking the processors whether the Sales Orders of their orders were paid, and booking those they say are:
every hour (`check_payments`), and from a processor's settings: its Check Payments button runs the hour's
check now in the background (`check_payments_now`), or asks about one Sales Order at once (`check_payment`).

The orders checked are the unpaid Sales Orders of the shops, within Polish Payments Settings' `lookback_days`,
whose gateway maps to the Mode of Payment of an enabled processor, but those a WooCommerce Order Import made
(`booking.is_imported`), which people finish by hand. Their WooCommerce orders are read through
conduit, 100 a request, with only the fields and meta the checks need. Each order is then checked and booked
under conduit's lock of the order, and what its processor said is kept in a Payment Confirmation:

- Paid, with the amount and currency the order still owes: an advance Payment Entry on the processor's
  clearing account, dated when it was paid, `reference_no` the processor's transaction id, unless the
  registry has the id already. Booked.
- Waiting: asked again the next hour, while the Sales Order is within `lookback_days`.
- Refused: nothing booked; the Sales Order gets a comment, as the customer has to pay another way.
- Needs Review: anything that doesn't add up, for a person. Asked again the next hour.

One order the processor fails to answer about never stops the others: it is logged and asked the next hour.
Only a processor that refuses the credentials or the account, or fails several orders in a row (an outage),
isn't asked again in the run. An order it refused to answer about, or answered oddly, while it answered others
normally in the same run, is parked: Needs Review, flagged Request Failed, and not asked again until a person
marks it dealt with.

Nothing is asked while the site's `integrations_live` is off (`live.py`): the hourly run skips, the buttons say
why.
"""

import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, cint, cstr, flt, getdate, now_datetime, strip_html, today
from frappe.utils.background_jobs import is_job_enqueued
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder

from polish_payments.booking import (
	BookingError,
	ImportedOrders,
	book_advance_payment,
	describe_rounding,
	find_booked_payment,
	get_amount_owed,
	get_order_payments,
	get_unpayable_reason,
	order_lock,
)
from polish_payments.live import skip_unless_live, throw_unless_live
from polish_payments.payment_methods import (
	GATEWAY_ID_FIELD,
	SETTINGS,
	get_payment_method_map,
	get_stored_gateway,
	has_stored_gateways,
)
from polish_payments.processors import (
	NEEDS_REVIEW,
	PAID,
	REFUSED,
	WAITING,
	CheckResult,
	Processor,
	ProcessorError,
	ProcessorUnavailable,
	UnexpectedAnswer,
	get_enabled_processors,
)
from polish_payments.transactions import savepoint

# A Payment Confirmation's statuses: what the processor said, Booked for a payment the app booked, Paid by Hand
# for one a person booked while it waited for them (the daily sweep's), and Order Cancelled for one that waited
# when its Sales Order was cancelled, which nothing asks about or counts any more
BOOKED = "Booked"
PAID_BY_HAND = "Paid by Hand"
ORDER_CANCELLED = "Order Cancelled"
# The statuses of a confirmation that still waits, for the processor or a person, which a cancel closes
OPEN_STATUSES = (WAITING, NEEDS_REVIEW)
DEFAULT_LOOKBACK_DAYS = 60
# How many orders in a row a processor may fail to answer about (unreachable, busy or failing, after the
# client's retries) before a run stops asking it: an outage
MAX_FAILED_IN_A_ROW = 3
# The issue of a confirmation whose order the processor refused to answer about, or answered oddly: the hourly
# check doesn't ask about it again until a person marks it dealt with
REQUEST_FAILED = "Request Failed"
# What the checks read of a WooCommerce order
ORDER_FIELDS = ["payment_method", "total", "currency", "meta_data"]
# What a Payment Confirmation says, whose change makes it saved (and versioned) again
KEPT_FIELDS = (
	"sales_order",
	"external_id",
	"status",
	"processor_status",
	"message",
	"details",
	"amount",
	"fee",
	"currency",
	"paid_at",
	"payment_entry",
	"issue",
	"issue_message",
	"issue_checked_on",
)
# The processor_status of a confirmation whose request failed
STATUS_REQUEST_FAILED = "request failed"


def check_payments(processor: str | None = None) -> None:
	"""
	Scheduler (hourly_long): check the unpaid Sales Orders of the enabled processors, or of the one named. Each
	order is committed when checked, under its lock, and one that fails is rolled back and logged, without
	stopping the others: the next run asks it again. A processor that can't be asked at all, or that failed to
	answer about several orders in a row, isn't asked again in this run (`Outages`). An order whose request
	failed (UnexpectedAnswer) is parked once the run is done, but only when the processor answered another
	order normally in the run: the fault is then the order's, not the processor's.
	"""
	processors = get_enabled_processors()
	if processor:
		processors = {mode: enabled for mode, enabled in processors.items() if enabled.name == processor}
	if not processors or skip_unless_live("Polish Payments' check of the payments"):
		return
	outages = Outages("Polish Payments' check of the payments")
	for sales_order, wc_order, processor in get_orders_to_check(processors):
		if outages.skips(processor):
			continue
		try:
			# Committed by check_order, under the order's lock
			confirmation = check_order(sales_order, wc_order, processor)
		except ProcessorError as error:
			rollback()
			outages.failed(processor, error, sales_order)
		except Exception:
			rollback()
			frappe.log_error(
				f"Checking the payment of {sales_order} failed",
				reference_doctype="Sales Order",
				reference_name=sales_order,
			)
		else:
			if confirmation and confirmation.flags.answered:
				outages.answered(processor)
	for sales_order, processor, error in outages.get_orders_to_park():
		try:
			park_order(sales_order, processor, error)
		except Exception:
			rollback()
			frappe.log_error(
				f"Parking {sales_order}, whose request to {processor.name} failed, failed",
				reference_doctype="Sales Order",
				reference_name=sales_order,
			)


class Outages:
	"""
	What a run learns of each processor. It stops asking one that can't be asked at all (ProcessorUnavailable:
	it refuses the credentials or the account), and one that MAX_FAILED_IN_A_ROW orders in a row couldn't be
	asked about, or got an unexpected answer for, as it is down. An order it couldn't be asked about is only
	logged and left: the next run asks again. One that got an unexpected answer is kept, to be parked when the
	processor answered another order as its API documents in the same run (`get_orders_to_park`).
	"""

	def __init__(self, run: str):
		self.run = run
		self.stopped = set()
		self.failed_in_a_row = defaultdict(int)
		# The processors that answered some order as their API documents
		self.working = set()
		self.unexpected = []

	def skips(self, processor: Processor) -> bool:
		return processor.name in self.stopped

	def answered(self, processor: Processor) -> None:
		"""
		The processor answered an order as its API documents
		"""
		self.failed_in_a_row[processor.name] = 0
		self.working.add(processor.name)

	def failed(self, processor: Processor, error: ProcessorError, sales_order: str) -> None:
		"""
		Log that the processor couldn't be asked about the order, or answered it unexpectedly, and stop asking it
		in this run when it can't be asked at all, or is down. Call it while handling the error, so its log has
		the traceback.
		"""
		self.failed_in_a_row[processor.name] += 1
		stops = (
			isinstance(error, ProcessorUnavailable)
			or self.failed_in_a_row[processor.name] >= MAX_FAILED_IN_A_ROW
		)
		if stops:
			self.stopped.add(processor.name)
		if isinstance(error, UnexpectedAnswer):
			self.unexpected.append((sales_order, processor, error))
		frappe.log_error(
			f"{self.run}: {processor.name} couldn't be asked"
			+ (", so it isn't asked again in this run" if stops else f" about {sales_order}"),
			reference_doctype="Sales Order",
			reference_name=sales_order,
		)

	def get_orders_to_park(self) -> list:
		"""
		(Sales Order, processor, error) of the orders whose request failed, of the processors
		that answered another order as their API documents in the run
		"""
		return [found for found in self.unexpected if found[1].name in self.working]


def commit():
	# Each order is booked for good once checked, as a Data Import does, before its lock is let go
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def rollback():
	frappe.db.rollback()


def get_orders_to_check(processors: dict[str, Processor]):
	"""
	(Sales Order, WooCommerce order, processor) of each unpaid Sales Order within the lookback whose order's
	gateway maps to an enabled processor's Mode of Payment, and that no WooCommerce Order Import made, but those
	whose processor refused to answer about them (`get_orders_not_asked`). A Sales Order whose gateway conduit
	keeps, and maps to none, isn't read from the shop; the others are, for the processors' meta and the gateway as
	it is now.
	"""
	method_map = get_payment_method_map()
	servers = sorted({server for (server, _), mode in method_map.items() if mode in processors})
	if not servers:
		return
	lookback_days = cint(frappe.db.get_single_value(SETTINGS, "lookback_days")) or DEFAULT_LOOKBACK_DAYS
	sales_orders = frappe.get_all(
		"Sales Order",
		filters={
			"docstatus": 1,
			"status": ["not in", ["Closed", "Completed"]],
			"woocommerce_server": ["in", servers],
			"woocommerce_id": ["is", "set"],
			"transaction_date": [">=", add_days(today(), -lookback_days)],
		},
		fields=[
			"name",
			"woocommerce_server",
			"woocommerce_id",
			"grand_total",
			"rounded_total",
			"advance_paid",
			*([GATEWAY_ID_FIELD] if has_stored_gateways() else []),
		],
		order_by="transaction_date asc, creation asc",
	)
	by_server = defaultdict(list)
	for row in sales_orders:
		if (gateway := get_stored_gateway(row)) and method_map.get((row.woocommerce_server, gateway)) not in (
			processors
		):
			continue
		if get_amount_owed(row) > 0:
			by_server[row.woocommerce_server].append(row)

	meta_keys = sorted({key for processor in processors.values() for key in processor.meta_keys})
	not_asked = get_orders_not_asked()
	imported = ImportedOrders()
	for server, rows in by_server.items():
		# Not one paid, parked, or a WooCommerce Order Import's, which people finish by hand
		rows = [
			row
			for row in rows
			if row.name not in not_asked
			and not imported.has(row.name, row.woocommerce_server, row.woocommerce_id)
			and not get_order_payments(row.name)
		]
		if not rows:
			continue
		try:
			wc_orders = load_orders(server, [row.woocommerce_id for row in rows], meta_keys)
		except Exception:
			frappe.log_error(f"The orders of {server} couldn't be read to check their payments")
			continue
		for row in rows:
			# The shop no longer lists an order it trashed or deleted, so its gateway isn't known
			wc_order = wc_orders.get(cstr(row.woocommerce_id))
			if not wc_order:
				continue
			mode_of_payment = method_map.get((server, cstr(wc_order.get("payment_method")).strip()))
			if processor := processors.get(mode_of_payment):
				yield row.name, wc_order, processor


def get_orders_not_asked() -> set[str]:
	"""
	The Sales Orders the hourly check doesn't ask about: those whose processor refused to answer about them, or
	answered oddly, until a person marks the confirmation's issue dealt with
	"""
	return set(
		frappe.get_all(
			"Payment Confirmation",
			filters={"issue": REQUEST_FAILED, "issue_checked_on": ["is", "not set"]},
			pluck="sales_order",
		)
	)


def load_orders(server: str, ids: list[str], meta_keys: list[str]) -> dict:
	"""
	The orders of a shop by id, through conduit, with only what the checks read
	"""
	return WooCommerceOrder.load_records(server, ids, ORDER_FIELDS, meta_keys=meta_keys)


def check_order(sales_order_name: str, wc_order, processor: Processor):
	"""
	Ask the processor about the order of a Sales Order, book what it says was paid, and keep what it said in
	the Payment Confirmation. All under conduit's lock of the order, as a pull may cancel, close or amend the
	Sales Order meanwhile, and committed before the lock is let go: a pull waiting for it then sees the payment,
	and closes, rather than cancels, an order the shop cancelled. None when the Sales Order takes no payment
	any more. The confirmation's `flags.answered` says whether the processor answered as its API documents.

	Raises:
		ProcessorError: The processor couldn't be asked, or answered unexpectedly (UnexpectedAnswer)
	"""
	with order_lock(sales_order_name):
		sales_order = frappe.get_doc("Sales Order", sales_order_name)
		if get_unpayable_reason(sales_order):
			return None
		result = processor.check(sales_order, wc_order)
		payment_entry = None
		if result.status == PAID:
			result, payment_entry = book(sales_order, processor, result)
		confirmation = record_confirmation(sales_order, processor, result, payment_entry)
		commit()
		confirmation.flags.answered = result.answered
		return confirmation


def park_order(sales_order_name: str, processor: Processor, error: UnexpectedAnswer):
	"""
	Park an order whose request failed while the processor answered others: its confirmation (the latest of the
	processor's for the Sales Order, else a new one) is Needs Review, with the processor's message, and flagged
	Request Failed, so the hourly check doesn't ask about it again until a person marks it dealt with. Under the
	order's lock, and committed before it is let go. None when the Sales Order takes no payment any more.
	"""
	with order_lock(sales_order_name):
		sales_order = frappe.get_doc("Sales Order", sales_order_name)
		if get_unpayable_reason(sales_order):
			return None
		latest = frappe.get_all(
			"Payment Confirmation",
			filters={"sales_order": sales_order_name, "processor": processor.name},
			order_by="creation desc",
			pluck="name",
			limit=1,
		)
		confirmation = record_confirmation(
			sales_order,
			processor,
			get_request_failed_result(error),
			None,
			name=latest[0] if latest else None,
		)
		commit()
		return confirmation


def get_request_failed_result(error: UnexpectedAnswer) -> CheckResult:
	"""
	What is kept of an order whose request failed: Needs Review, with the processor's message
	"""
	return CheckResult(
		NEEDS_REVIEW,
		processor_status=STATUS_REQUEST_FAILED,
		message=strip_html(cstr(error)),
		request_failed=True,
	)


def book(sales_order, processor: Processor, result: CheckResult) -> tuple[CheckResult, str | None]:
	"""
	Book what the processor says was paid, unless the registry has its transaction or it doesn't add up. The
	result to keep, and the Payment Entry that books it.
	"""
	if not result.external_id:
		return review(result, _("{0} gave no transaction id").format(processor.name)), None
	# A processor that gives no date is taken as paid when the check first saw it paid
	result.paid_at = result.paid_at or get_first_seen_paid(
		sales_order.name, processor.name, result.external_id
	)
	if booked := find_booked_payment(result.external_id):
		if pays_order(booked, sales_order.name):
			result.message = _("Booked already on {0}").format(booked)
			return result, booked
		return review(
			result,
			_("Transaction {0} is booked on {1}, which doesn't pay this Sales Order").format(
				result.external_id, booked
			),
		), None
	if cstr(result.currency).upper() != cstr(sales_order.currency).upper():
		return review(
			result,
			_("{0}'s currency {1} isn't the Sales Order's {2}").format(
				processor.name, result.currency, sales_order.currency
			),
		), None
	outstanding = get_amount_owed(sales_order)
	if flt(result.amount, 2) != flt(outstanding, 2):
		return review(
			result,
			_("{0}'s amount {1} isn't what the Sales Order owes ({2})").format(
				processor.name, flt(result.amount, 2), flt(outstanding, 2)
			)
			+ describe_rounding(sales_order),
		), None

	try:
		# A booking that fails takes back what it queued for the commit too: the invoice job the Payment Entry's
		# submit queued, through the Sales Order's on_change
		with savepoint("polish_payments_booking"):
			payment_entry = book_advance_payment(
				sales_order,
				mode_of_payment=processor.get_mode_of_payment(),
				amount=flt(result.amount),
				paid_on=getdate(result.paid_at),
				reference_no=result.external_id,
			)
	except Exception as error:
		frappe.clear_messages()
		if not isinstance(error, BookingError):
			frappe.log_error(
				f"Booking the payment of {sales_order.name} failed",
				reference_doctype="Sales Order",
				reference_name=sales_order.name,
			)
		return review(result, _("Not booked: {0}").format(strip_html(cstr(error)))), None
	result.message = _("Booked")
	return result, payment_entry.name


def review(result: CheckResult, message: str) -> CheckResult:
	result.status = NEEDS_REVIEW
	result.message = message
	return result


def pays_order(payment_entry: str, sales_order: str) -> bool:
	return bool(
		frappe.db.exists(
			"Payment Entry Reference",
			{"parent": payment_entry, "reference_doctype": "Sales Order", "reference_name": sales_order},
		)
	)


def get_first_seen_paid(sales_order: str, processor: str, external_id: str):
	"""
	When the check first saw the transaction paid, for a processor that gives no date: as its Payment
	Confirmation keeps it from an earlier check that couldn't book it, else now
	"""
	name = find_confirmation(sales_order, processor, external_id)
	return (name and frappe.db.get_value("Payment Confirmation", name, "paid_at")) or now_datetime()


def find_confirmation(sales_order: str, processor: str, external_id: str | None) -> str | None:
	"""
	The Payment Confirmation of a processor's transaction, by its id, when it is of the same WooCommerce order
	(an amended Sales Order's included); else, the Sales Order's one of the processor that has no id yet
	"""
	if external_id and (name := get_confirmation_of_transaction(processor, external_id)):
		if is_same_order(frappe.db.get_value("Payment Confirmation", name, "sales_order"), sales_order):
			return name
	names = frappe.get_all(
		"Payment Confirmation",
		filters={"sales_order": sales_order, "processor": processor, "external_id": ["is", "not set"]},
		order_by="creation desc",
		pluck="name",
		limit=1,
	)
	return names[0] if names else None


def get_confirmation_of_transaction(processor: str, external_id: str) -> str | None:
	return frappe.db.get_value("Payment Confirmation", {"processor": processor, "external_id": external_id})


def is_same_order(sales_order: str, other: str) -> bool:
	"""
	Whether two Sales Orders are of the same WooCommerce order, as an amendment is
	"""
	if sales_order == other:
		return True
	fields = ["woocommerce_server", "woocommerce_id"]
	first = frappe.db.get_value("Sales Order", sales_order, fields)
	return bool(first and first[1]) and first == frappe.db.get_value("Sales Order", other, fields)


def record_confirmation(
	sales_order,
	processor: Processor,
	result: CheckResult,
	payment_entry: str | None,
	status: str | None = None,
	name: str | None = None,
):
	"""
	Keep what the processor said in the Payment Confirmation of the transaction (or the one named). It is
	saved, and versioned, only when that changed; otherwise only when it was asked is written. Its status is
	Booked when a Payment Entry books it, else what the processor said, unless another is given (the sweep's
	Paid by Hand).
	"""
	status = status or (BOOKED if payment_entry else result.status)
	name = name or find_confirmation(sales_order.name, processor.name, result.external_id)
	external_id = result.external_id
	# A transaction confirmed for another order keeps its confirmation, and this order gets one without its id
	if external_id and get_confirmation_of_transaction(processor.name, external_id) not in (None, name):
		external_id = None
	doc = frappe.get_doc("Payment Confirmation", name) if name else frappe.new_doc("Payment Confirmation")
	previous_status = doc.status
	before = {fieldname: doc.get(fieldname) for fieldname in KEPT_FIELDS}
	doc.update(
		{
			"sales_order": sales_order.name,
			"woocommerce_server": sales_order.get("woocommerce_server"),
			"woocommerce_id": sales_order.get("woocommerce_id"),
			"processor": processor.name,
			"external_id": external_id or doc.external_id,
			"status": status,
			"processor_status": result.processor_status,
			"message": result.message,
			"details": json.dumps(result.details, indent=1, sort_keys=True, default=str)
			if result.details
			else None,
		}
	)
	# What a processor said was paid is kept also when it couldn't be booked
	if result.amount is not None:
		doc.update(
			{"amount": result.amount, "currency": result.currency, "paid_at": doc.paid_at or result.paid_at}
		)
	if result.fee is not None:
		doc.fee = result.fee
	if payment_entry:
		doc.payment_entry = payment_entry
	# Not asked again until a person marks it dealt with, which a new failure undoes; an answer clears it, on
	# every confirmation of the order's (a parked one may be another than the one the answer is kept on)
	if result.request_failed:
		doc.update(
			{
				"issue": REQUEST_FAILED,
				"issue_message": _(
					"{0} refused to answer about this order, or answered as its API doesn't say: {1}. The hourly check doesn't ask about it again until this is marked dealt with."
				).format(processor.name, result.message),
				"issue_checked_on": None,
			}
		)
	elif doc.issue == REQUEST_FAILED:
		doc.update({"issue": None, "issue_message": None, "issue_checked_on": None})
	if not result.request_failed:
		clear_request_failed(sales_order.name, processor.name, but=doc.name)

	checked_at = now_datetime()
	if doc.is_new() or any(not same(before[fieldname], doc.get(fieldname)) for fieldname in KEPT_FIELDS):
		doc.last_checked = checked_at
		doc.flags.ignore_permissions = True
		doc.save()
	else:
		doc.db_set("last_checked", checked_at, update_modified=False)

	if status == REFUSED and previous_status != REFUSED:
		frappe.get_doc("Sales Order", sales_order.name).add_comment(
			"Comment",
			_("{0} refused the payment ({1}): the customer has to pay another way. {2}").format(
				processor.name, result.processor_status, result.message
			),
		)
	return doc


def clear_request_failed(sales_order: str, processor: str, but: str | None = None) -> None:
	"""
	Unpark the Sales Order's confirmations of the processor whose request failed, as it answered since
	"""
	for name in frappe.get_all(
		"Payment Confirmation",
		filters={
			"sales_order": sales_order,
			"processor": processor,
			"issue": REQUEST_FAILED,
			"name": ["!=", but or ""],
		},
		pluck="name",
	):
		doc = frappe.get_doc("Payment Confirmation", name)
		doc.update({"issue": None, "issue_message": None, "issue_checked_on": None})
		doc.flags.ignore_permissions = True
		doc.save()


def close_confirmations(sales_order: str) -> None:
	"""
	Close the Sales Order's confirmations that still wait (Waiting, Needs Review), as it was cancelled: Order
	Cancelled, which the hourly check doesn't ask about and no card counts, without a Request Failed flag. What
	the processor said stays (and the confirmation's earlier versions). Refused, Booked and Paid by Hand are
	facts and stay. An amendment of the order that its processor confirms takes the confirmation of the same
	transaction over again.
	"""
	for name in frappe.get_all(
		"Payment Confirmation",
		filters={"sales_order": sales_order, "status": ["in", OPEN_STATUSES]},
		pluck="name",
	):
		doc = frappe.get_doc("Payment Confirmation", name)
		doc.update({"status": ORDER_CANCELLED, "message": _("Sales Order cancelled")})
		if doc.issue == REQUEST_FAILED:
			doc.update({"issue": None, "issue_message": None, "issue_checked_on": None})
		doc.flags.ignore_permissions = True
		doc.save()


def same(stored, value) -> bool:
	if isinstance(stored, int | float) or isinstance(value, int | float):
		return flt(stored, 2) == flt(value, 2)
	return cstr(stored) == cstr(value)


@frappe.whitelist(methods=["POST"])
def check_payments_now(processor: str) -> bool:
	"""
	A processor's settings' Check Payments, for every order: the hour's check of that processor, now, in the
	background. Whether it was queued: False when such a run is queued or running already. Needs Payment Entry
	create, as it may book them.
	"""
	frappe.has_permission("Payment Entry", "create", throw=True)
	if processor not in {enabled.name for enabled in get_enabled_processors().values()}:
		frappe.throw(_("{0} isn't enabled, or has no Mode of Payment").format(processor))
	throw_unless_live(processor)
	job_id = f"polish_payments_check_payments::{processor}"
	if is_job_enqueued(job_id):
		return False
	frappe.enqueue(
		"polish_payments.tasks.check_payments.check_payments",
		queue="long",
		job_id=job_id,
		deduplicate=True,
		processor=processor,
	)
	return True


@frappe.whitelist(methods=["POST"])
def check_payment(sales_order: str) -> dict:
	"""
	A processor's settings' Check Payments, for one Sales Order: ask its processor now, whatever its date, and
	book what it says was paid. Needs Payment Entry create, as it may book one.
	"""
	frappe.has_permission("Payment Entry", "create", throw=True)
	doc = frappe.get_doc("Sales Order", sales_order)
	doc.check_permission("read")
	if reason := get_unpayable_reason(doc):
		frappe.throw(_("Sales Order {0} takes no payment: {1}").format(doc.name, reason))
	if not (doc.get("woocommerce_server") and doc.get("woocommerce_id")):
		frappe.throw(_("Sales Order {0} isn't a WooCommerce order's").format(doc.name))
	processors = get_enabled_processors()
	if not processors:
		frappe.throw(_("No payment processor is enabled"))
	throw_unless_live(", ".join(processor.name for processor in processors.values()))

	meta_keys = sorted({key for processor in processors.values() for key in processor.meta_keys})
	wc_order = load_orders(doc.woocommerce_server, [doc.woocommerce_id], meta_keys).get(
		cstr(doc.woocommerce_id)
	)
	if not wc_order:
		frappe.throw(_("{0} doesn't list order {1}").format(doc.woocommerce_server, doc.woocommerce_id))
	payment_method = cstr(wc_order.get("payment_method")).strip()
	processor = processors.get(get_payment_method_map().get((doc.woocommerce_server, payment_method)))
	if not processor:
		frappe.throw(
			_(
				"The order's payment method {0} doesn't map to an enabled processor's Mode of Payment in Polish Payments Settings"
			).format(frappe.bold(payment_method or _("(none)")))
		)
	try:
		confirmation = check_order(doc.name, wc_order, processor)
	except ProcessorError as error:
		frappe.throw(_("{0} couldn't be asked: {1}").format(processor.name, str(error)))
	if not confirmation:
		frappe.throw(_("Sales Order {0} takes no payment").format(doc.name))
	return {
		"name": confirmation.name,
		"status": confirmation.status,
		"message": confirmation.message,
		"payment_entry": confirmation.payment_entry,
		"processor": processor.name,
	}
