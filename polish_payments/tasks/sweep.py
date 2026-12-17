"""
The daily sweep of what got stuck after a payment, and the lists of what waits for a person. The owner chose
(2026-12-15) to retry what the app can and list the rest:

- **Paid but not invoiced.** A Sales Order a booking of the app's paid in full, whose invoice job failed or
  never ran: invoiced again (`invoices.make_invoice`). One it still can't invoice stays listed; one that waits
  for its fiscal receipt, by design, doesn't.
- **Needs Review, then booked by hand.** The hourly check leaves a paid order alone, so its confirmation stayed
  Needs Review for good. Once submitted Payment Entries pay its Sales Order in full, the processor is asked
  again and the confirmation becomes Paid by Hand, keeping what it says now. The app books nothing and
  invoices nothing for it: an order paid by hand is left to people. One paid in part stays Needs Review; one
  the sweep couldn't ask about (integrations off, the shop or the processor not answering) is asked again the
  next day, and listed meanwhile.
- **The total rose after the payment was booked** (conduit's Update Items, when the shop's order changed): the
  confirmation is flagged Total Rose, and the Sales Order commented. Only flagged; the flag goes once the
  order owes nothing again, or is closed.
- **A bank transfer order without its proforma**, whose job failed or never ran: queued again
  (`proformas.enqueue_missing_proformas`). One still without counts on the Unpaid Bank Transfers card.
- **A refund in the processor after the payment was booked:** the payments booked within `lookback_days` (by
  the app or by hand) are asked again; one the processor says was given back is flagged Refunded, and the app
  doesn't invoice its order until a person marks the flag dealt with. Only flagged.
- **Both**, a payment refunded whose order's total rose too: flagged Refunded and Total Rose, one flag that is
  each of the two, and odd enough to be listed with the payments to review too. Neither overwrites the other,
  so a person's mark lasts. A refund a person dealt with stays dealt with until a new refund (`refund_checked_on`),
  while a total that rises or falls since is flagged again.

None of it touches a Sales Order a WooCommerce Order Import made (`booking.is_imported`): people finish those by
hand.

A person marks a flag dealt with on the confirmation (Mark Issue Dealt With); a new flag lists it again. The
lists are `get_stuck_payments`, and a Custom Number Card method each (CLAUDE.md, Desk).

Asking the processors needs the site's `integrations_live` (`live.py`): without it the sweep does what needs no
call out, and logs that it skipped the rest.
"""

import logging
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, cint, cstr, flt, fmt_money, now_datetime, today
from woocommerce_conduit.tasks.order_status import get_order_invoices

from polish_payments.booking import (
	ImportedOrders,
	find_booked_payment,
	get_amount_owed,
	get_order_payments,
	get_order_total,
	order_lock,
)
from polish_payments.live import skip_unless_live
from polish_payments.payment_methods import SETTINGS
from polish_payments.processors import ProcessorError, UnexpectedAnswer, get_enabled_processors
from polish_payments.tasks import check_payments, invoices, proformas
from polish_payments.tasks.check_payments import (
	BOOKED,
	DEFAULT_LOOKBACK_DAYS,
	PAID_BY_HAND,
	Outages,
	get_request_failed_result,
	record_confirmation,
)

CONFIRMATION = "Payment Confirmation"
NEEDS_REVIEW = "Needs Review"
# The issues the sweep flags on a confirmation, for a person
TOTAL_ROSE = "Total Rose"
REFUNDED = "Refunded"
# Both at once: its message is the refund's (kept on its own, `refund_message`), then the risen total's
REFUNDED_AND_TOTAL_ROSE = "Refunded and Total Rose"
REFUND_ISSUES = (REFUNDED, REFUNDED_AND_TOTAL_ROSE)
TOTAL_ROSE_ISSUES = (TOTAL_ROSE, REFUNDED_AND_TOTAL_ROSE)
# What get_order_total reads of a Sales Order
GRAND_TOTALS = ["grand_total", "rounded_total"]
# The states that wait for a person, as get_stuck_payments lists them
UNINVOICED = "uninvoiced"
# Needs Review confirmations whose order a person paid in full, which the sweep couldn't ask about yet
UNSETTLED = "paid_by_hand_unsettled"
STATES = (UNINVOICED, "needs_review", UNSETTLED, "total_rose", "refunded")


def sweep() -> None:
	"""
	Scheduler (daily_long): flag the totals that rose, ask the processors about the confirmations a person may
	have to look at, invoice again the orders paid and not invoiced, and queue again the proformas of the bank
	transfer orders that have none. Each item is committed once done; one
	that fails is rolled back and logged, without stopping the others.
	"""
	flag_risen_totals()
	clear_stale_refunds()
	# The processors first, so an order refunded before its invoice was made isn't invoiced now
	if not skip_unless_live("Polish Payments' daily sweep of the processors' payments"):
		recheck_confirmations()
	retry_invoices()
	proformas.enqueue_missing_proformas()


def commit():
	# Each item is settled for good once done, as the hourly check does
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def rollback():
	frappe.db.rollback()


def run_each(items, work, describe) -> None:
	for item in items:
		try:
			work(item)
			commit()
		except Exception:
			rollback()
			frappe.log_error(f"Polish Payments' daily sweep: {describe(item)} failed")


# Paid but not invoiced


def get_uninvoiced_orders() -> list[str]:
	"""
	The Sales Orders a booking of the app's paid in full that have no invoice yet: submitted, not On Hold,
	Closed or Completed, uninvoiced. Not those the app leaves so on purpose: a consumer's that waits for its
	fiscal receipt, and one whose payment its processor says was refunded, until a person marks it dealt with
	(listed as such).
	"""
	confirmation = frappe.qb.DocType(CONFIRMATION)
	sales_order = frappe.qb.DocType("Sales Order")
	payment_entry = frappe.qb.DocType("Payment Entry")
	rows = (
		frappe.qb.from_(confirmation)
		.join(sales_order)
		.on(sales_order.name == confirmation.sales_order)
		.join(payment_entry)
		.on(payment_entry.name == confirmation.payment_entry)
		.select(
			sales_order.name,
			sales_order.customer,
			sales_order.grand_total,
			sales_order.rounded_total,
			sales_order.advance_paid,
			sales_order.woocommerce_server,
			sales_order.woocommerce_id,
		)
		.distinct()
		.where(
			(confirmation.status == BOOKED)
			& (payment_entry.docstatus == 1)
			& (sales_order.docstatus == 1)
			& (sales_order.status.notin(invoices.UNINVOICEABLE_STATUSES))
			& (sales_order.per_billed == 0)
		)
		.orderby(sales_order.name)
	).run(as_dict=True)
	imported = ImportedOrders()
	return [
		row.name
		for row in rows
		if flt(get_amount_owed(row), 2) <= 0
		and not imported.has(row.name, row.woocommerce_server, row.woocommerce_id)
		and not invoices.waits_for_receipt(row)
		and not invoices.get_refunded_confirmation(row.name)
	]


def retry_invoices() -> None:
	run_each(
		get_uninvoiced_orders(),
		invoices.make_invoice,
		lambda sales_order: f"the invoice of {sales_order}",
	)


# The total rose after the payment was booked


def flag_risen_totals() -> None:
	"""
	Flag the Booked confirmations, whose Payment Entry is still submitted, whose Sales Order owes something
	again, and unflag those that no longer do
	"""
	confirmation = frappe.qb.DocType(CONFIRMATION)
	sales_order = frappe.qb.DocType("Sales Order")
	payment_entry = frappe.qb.DocType("Payment Entry")
	rows = (
		frappe.qb.from_(confirmation)
		.join(sales_order)
		.on(sales_order.name == confirmation.sales_order)
		.left_join(payment_entry)
		.on(payment_entry.name == confirmation.payment_entry)
		.select(
			confirmation.name,
			confirmation.status,
			confirmation.issue,
			confirmation.refund_message,
			confirmation.amount,
			confirmation.currency,
			payment_entry.docstatus.as_("payment_docstatus"),
			sales_order.name.as_("sales_order"),
			sales_order.woocommerce_server,
			sales_order.woocommerce_id,
			sales_order.docstatus,
			sales_order.status.as_("order_status"),
			sales_order.grand_total,
			sales_order.rounded_total,
			sales_order.advance_paid,
		)
		.where(
			((confirmation.status == BOOKED) & (sales_order.docstatus == 1) & (payment_entry.docstatus == 1))
			| confirmation.issue.isin(TOTAL_ROSE_ISSUES)
		)
	).run(as_dict=True)
	imported = ImportedOrders()
	rows = [
		row for row in rows if not imported.has(row.sales_order, row.woocommerce_server, row.woocommerce_id)
	]
	run_each(rows, flag_risen_total, lambda row: f"the total of {row.sales_order}")


def flag_risen_total(row) -> None:
	"""
	Flag Total Rose on a confirmation whose order owes something again, or unflag it, keeping a Refunded flag
	"""
	refund_message = row.refund_message if row.issue in REFUND_ISSUES else None
	owed = flt(get_amount_owed(row), 2)
	# A payment booked and still submitted, on an order still open, that owes something again
	rose = (
		row.status == BOOKED
		and row.payment_docstatus == 1
		and row.docstatus == 1
		and row.order_status != "Closed"
		and owed > 0
	)
	if rose:
		flag_issues(row.name, refund_message=refund_message, total_rose_message=get_total_rose_message(row))
	elif row.issue in TOTAL_ROSE_ISSUES:
		# Its Refunded flag stays, as dealt with as it was
		flag_issues(row.name, refund_message=refund_message)


def get_total_rose_message(row) -> str:
	"""
	What the Total Rose flag says of a confirmation (its `amount` and `currency`) and its Sales Order (its totals
	and `advance_paid`)
	"""
	return _(
		"Its Sales Order's total rose to {0} after its payment of {1} was booked: it owes {2}. The app does nothing about it: take the rest from the customer, or settle it with them."
	).format(
		fmt_money(get_order_total(row), currency=row.currency),
		fmt_money(row.amount, currency=row.currency),
		fmt_money(flt(get_amount_owed(row), 2), currency=row.currency),
	)


# Asking the processors again


def recheck_confirmations() -> None:
	"""
	Ask each enabled processor again about its confirmations that a person may have to look at: those Needs
	Review whose Sales Order a person has paid in full since, and the payments booked within `lookback_days`, for
	a refund. Each is committed under its order's lock. One the processor couldn't be asked about is left, and
	asked the next day; a processor that can't be asked at all, or is down, isn't asked again in this run
	(`check_payments.Outages`).
	"""
	processors = {processor.name: processor for processor in get_enabled_processors().values()}
	if not processors:
		return
	rows = [*get_paid_by_hand_rows(processors), *get_booked_rows(processors)]
	orders = load_wc_orders(rows, processors)
	outages = Outages("Polish Payments' daily sweep")
	for row in rows:
		processor = processors[row.processor]
		wc_order = orders.get((row.woocommerce_server, cstr(row.woocommerce_id)))
		if outages.skips(processor):
			continue
		if not wc_order:
			# Left as it is, and asked again tomorrow: a Needs Review one is listed meanwhile (UNSETTLED)
			log_warning(
				f"{row.name}: the shop's order of {row.sales_order} couldn't be read, so it wasn't asked"
			)
			continue
		try:
			with order_lock(row.sales_order):
				if row.status == NEEDS_REVIEW:
					result = settle_paid_by_hand(row, wc_order, processor)
				else:
					result = check_refund(row, wc_order, processor)
				# Before the lock is let go, as the hourly check does
				commit()
		except ProcessorError as error:
			rollback()
			outages.failed(processor, error, row.sales_order)
		except Exception:
			rollback()
			frappe.log_error(f"Polish Payments' daily sweep: {row.name} of {row.sales_order} failed")
		else:
			if result and result.answered:
				outages.answered(processor)


def get_paid_by_hand_rows(processors: dict | None = None) -> list:
	"""
	The Needs Review confirmations (of the processors given) whose Sales Order submitted Payment Entries now pay
	in full. One paid in part stays Needs Review.
	"""
	filters = {"status": NEEDS_REVIEW}
	if processors is not None:
		filters["processor"] = ["in", list(processors)]
	rows = frappe.get_all(
		CONFIRMATION,
		filters=filters,
		fields=["name", "sales_order", "processor", "status", "woocommerce_server", "woocommerce_id"],
		order_by="creation asc",
	)
	imported = ImportedOrders()
	return [
		row
		for row in rows
		if not imported.has(row.sales_order, row.woocommerce_server, row.woocommerce_id)
		and frappe.db.get_value("Sales Order", row.sales_order, "docstatus") == 1
		and get_payments_in_full(row.sales_order)
	]


def get_booked_rows(processors: dict) -> list:
	"""
	The confirmations of the processors whose payment was booked, by the app or by hand, within
	`lookback_days`, not flagged Refunded already (alone, or with Total Rose), and whose Sales Order is still
	submitted
	"""
	lookback_days = cint(frappe.db.get_single_value(SETTINGS, "lookback_days")) or DEFAULT_LOOKBACK_DAYS
	rows = frappe.get_all(
		CONFIRMATION,
		filters={
			"status": ["in", [BOOKED, PAID_BY_HAND]],
			"processor": ["in", list(processors)],
			"issue": ["not in", REFUND_ISSUES],
			"paid_at": [">=", add_days(today(), -lookback_days)],
		},
		fields=["name", "sales_order", "processor", "status", "woocommerce_server", "woocommerce_id"],
		order_by="paid_at asc",
	)
	imported = ImportedOrders()
	return [
		row
		for row in rows
		if not imported.has(row.sales_order, row.woocommerce_server, row.woocommerce_id)
		and frappe.db.get_value("Sales Order", row.sales_order, "docstatus") == 1
	]


def load_wc_orders(rows, processors: dict) -> dict:
	"""
	The WooCommerce orders of the confirmations, by (shop, id), read through conduit with the processors' meta.
	A shop that can't be read is left out, and logged.
	"""
	ids = defaultdict(set)
	for row in rows:
		if row.woocommerce_server and row.woocommerce_id:
			ids[row.woocommerce_server].add(cstr(row.woocommerce_id))
	meta_keys = sorted({key for processor in processors.values() for key in processor.meta_keys})
	orders = {}
	for server, server_ids in ids.items():
		try:
			loaded = check_payments.load_orders(server, sorted(server_ids), meta_keys)
		except Exception:
			frappe.log_error(f"The orders of {server} couldn't be read for Polish Payments' daily sweep")
			continue
		orders.update({(server, cstr(wc_id)): wc_order for wc_id, wc_order in loaded.items()})
	return orders


def get_submitted_payments(sales_order: str) -> list[str]:
	"""
	The submitted Payment Entries that pay a Sales Order, directly or through its invoices
	"""
	payments = get_order_payments(sales_order)
	if not payments:
		return []
	return frappe.get_all(
		"Payment Entry",
		filters={"name": ["in", payments], "docstatus": 1},
		order_by="posting_date asc, creation asc",
		pluck="name",
	)


def get_payments_in_full(sales_order: str) -> list[str]:
	"""
	The submitted Payment Entries that pay a Sales Order, directly or through its invoices, when what they
	allocate to them comes to its total; else none
	"""
	payments = get_submitted_payments(sales_order)
	if not payments:
		return []
	invoices = {row.name for row in get_order_invoices(sales_order)}
	allocated = sum(
		flt(row.allocated_amount)
		for row in frappe.get_all(
			"Payment Entry Reference",
			filters={
				"parent": ["in", payments],
				"reference_doctype": ["in", ["Sales Order", "Sales Invoice"]],
			},
			fields=["reference_doctype", "reference_name", "allocated_amount"],
		)
		if (row.reference_doctype, row.reference_name) == ("Sales Order", sales_order)
		or (row.reference_doctype == "Sales Invoice" and row.reference_name in invoices)
	)
	total = get_order_total(frappe.db.get_value("Sales Order", sales_order, GRAND_TOTALS, as_dict=True))
	return payments if flt(allocated, 2) >= flt(total, 2) > 0 else []


def settle_paid_by_hand(row, wc_order, processor):
	"""
	A Needs Review confirmation whose Sales Order a person paid in full since: Paid by Hand, with what the
	processor says now, on the Payment Entry that books its transaction (the registry's) or else the order's
	first
	"""
	payments = get_payments_in_full(row.sales_order)
	if not payments:
		return
	sales_order = frappe.get_doc("Sales Order", row.sales_order)
	try:
		result = processor.check(sales_order, wc_order)
	except UnexpectedAnswer as error:
		# Paid by hand, it is settled even when the processor won't answer about it: there is nothing left to ask
		result = get_request_failed_result(error)
		result.request_failed = False
	booked = find_booked_payment(result.external_id) if result.external_id else None
	payment_entry = booked if booked in payments else payments[0]
	result.message = _("Paid by hand on {0}, so Polish Payments books nothing. {1} says now: {2}").format(
		payment_entry, processor.name, result.message or _(result.status)
	)
	confirmation = record_confirmation(
		sales_order, processor, result, payment_entry, status=PAID_BY_HAND, name=row.name
	)
	if result.refunded:
		flag_refund(confirmation.name, processor, result)
	return result


def check_refund(row, wc_order, processor):
	"""
	Whether the processor says a payment booked was given back: flagged if so, and only flagged. A processor
	that can't or won't answer raises, so the run logs it and asks again the next day
	"""
	result = processor.check(frappe.get_doc("Sales Order", row.sales_order), wc_order)
	if result.refunded:
		flag_refund(row.name, processor, result)
	else:
		frappe.db.set_value(CONFIRMATION, row.name, "last_checked", now_datetime(), update_modified=False)
	return result


def flag_refund(confirmation: str, processor, result) -> None:
	"""
	Flag a new refund on a confirmation, keeping a Total Rose flag, its message made again from the Sales Order
	"""
	doc = frappe.db.get_value(
		CONFIRMATION, confirmation, ["issue", "sales_order", "amount", "currency"], as_dict=True
	)
	total_rose_message = None
	if doc.issue in TOTAL_ROSE_ISSUES:
		order = frappe.db.get_value(
			"Sales Order", doc.sales_order, [*GRAND_TOTALS, "advance_paid"], as_dict=True
		)
		if flt(get_amount_owed(order), 2) > 0:
			total_rose_message = get_total_rose_message(frappe._dict({**order, **doc}))
	flag_issues(
		confirmation,
		refund_message=_(
			"{0} says the payment booked was given back ({1}). The app does nothing about it and won't invoice the order: settle it, and the order's invoice, by hand."
		).format(processor.name, result.processor_status or result.message),
		total_rose_message=total_rose_message,
		new_refund=True,
	)


def log_warning(message: str) -> None:
	logger = frappe.logger("polish_payments", allow_site=True)
	if logger.level > logging.WARNING:
		logger.setLevel(logging.WARNING)
	logger.warning(f"Polish Payments' daily sweep: {message}")


# The flags


def flag_issues(
	confirmation: str,
	*,
	refund_message: str | None = None,
	total_rose_message: str | None = None,
	new_refund: bool = False,
) -> None:
	"""
	Flag a confirmation Refunded, Total Rose, or both (Refunded and Total Rose: the refund's message, then the
	total's), or unflag it when neither is given. A flag is never lost to the other, so neither undoes a person's
	mark by turns. `new_refund`: the processor said now that it was given back, which opens the refund again.
	"""
	if refund_message and total_rose_message:
		issue, message = REFUNDED_AND_TOTAL_ROSE, f"{refund_message}\n\n{total_rose_message}"
	elif refund_message:
		issue, message = REFUNDED, refund_message
	elif total_rose_message:
		issue, message = TOTAL_ROSE, total_rose_message
	else:
		clear_issue(confirmation)
		return
	set_issue(confirmation, issue, message, refund_message=refund_message, new_refund=new_refund)


def set_issue(
	confirmation: str,
	issue: str,
	message: str,
	*,
	refund_message: str | None = None,
	new_refund: bool = False,
) -> None:
	"""
	Flag an issue on a confirmation, for a person. A new issue, or the same one saying something new, is listed
	again even when a person marked the earlier one dealt with; its Sales Order is commented on. The refund a
	person dealt with (`refund_checked_on`) stays dealt with whatever the risen total does, until a new refund:
	a Refunded flag alone is then as dealt with as its refund.
	"""
	doc = frappe.get_doc(CONFIRMATION, confirmation)
	if doc.issue == issue and doc.issue_message == message and not new_refund:
		return
	if (doc.issue, doc.issue_message) != (issue, message):
		doc.issue_checked_on = None
	if new_refund or not refund_message:
		doc.refund_checked_on = None
	if issue == REFUNDED:
		doc.issue_checked_on = doc.refund_checked_on
	doc.update({"issue": issue, "issue_message": message, "refund_message": refund_message})
	doc.flags.ignore_permissions = True
	doc.save()
	if frappe.db.exists("Sales Order", doc.sales_order):
		invoices.comment_once(
			frappe.get_doc("Sales Order", doc.sales_order),
			_("Payment Confirmation {0}: {1}").format(doc.name, message),
		)


def clear_issue(confirmation: str) -> None:
	doc = frappe.get_doc(CONFIRMATION, confirmation)
	doc.update(
		{
			"issue": None,
			"issue_message": None,
			"issue_checked_on": None,
			"refund_message": None,
			"refund_checked_on": None,
		}
	)
	doc.flags.ignore_permissions = True
	doc.save()


def clear_stale_refunds() -> None:
	"""
	Unflag Refunded on the confirmations no longer booked: their Payment Entry was cancelled, and the hourly
	check took them up again
	"""
	names = frappe.get_all(
		CONFIRMATION,
		filters={"issue": ["in", REFUND_ISSUES], "status": ["not in", [BOOKED, PAID_BY_HAND]]},
		pluck="name",
	)
	run_each(names, clear_issue, lambda name: f"unflagging {name}")


# What waits for a person


def get_open_issue_filters(state: str) -> dict:
	"""
	The confirmations whose flag (`total_rose`, `refunded`) waits for a person: a risen total not marked dealt
	with, a refund not marked dealt with, alone or both at once
	"""
	if state == "refunded":
		return {"issue": ["in", list(REFUND_ISSUES)], "refund_checked_on": ["is", "not set"]}
	return {"issue": ["in", list(TOTAL_ROSE_ISSUES)], "issue_checked_on": ["is", "not set"]}


def get_payments_to_review() -> list[str]:
	"""
	The confirmations for a person to review: Needs Review, and those flagged Refunded and Total Rose, which no
	one marked dealt with, as that is odd
	"""
	confirmation = frappe.qb.DocType(CONFIRMATION)
	return (
		frappe.qb.from_(confirmation)
		.select(confirmation.name)
		.where(
			(confirmation.status == NEEDS_REVIEW)
			| ((confirmation.issue == REFUNDED_AND_TOTAL_ROSE) & confirmation.issue_checked_on.isnull())
		)
		.orderby(confirmation.creation)
	).run(pluck=True)


def get_state(state: str) -> dict:
	"""
	One state that waits for a person: its count, the names, and the list that shows them
	"""
	if state == UNINVOICED:
		names = get_uninvoiced_orders()
		doctype, route_options = "Sales Order", {"name": ["in", names or [""]]}
	elif state == "needs_review":
		names = get_payments_to_review()
		doctype, route_options = CONFIRMATION, {"name": ["in", names or [""]]}
	elif state == UNSETTLED:
		names = [row.name for row in get_paid_by_hand_rows()]
		doctype, route_options = CONFIRMATION, {"name": ["in", names or [""]]}
	elif state in ("total_rose", "refunded"):
		route_options = get_open_issue_filters(state)
		names = frappe.get_all(CONFIRMATION, filters=route_options, order_by="creation asc", pluck="name")
		doctype = CONFIRMATION
	else:
		frappe.throw(_("Unknown state {0}: one of {1}").format(state, ", ".join(STATES)))
	return {
		"count": len(names),
		"names": names,
		"doctype": doctype,
		"route": ["List", doctype],
		"route_options": route_options,
	}


@frappe.whitelist()
def get_stuck_payments() -> dict:
	"""
	What waits for a person after a payment, by state: `uninvoiced` (Sales Orders paid by the app and not
	invoiced), `needs_review` (Payment Confirmations: Needs Review, and those flagged Refunded and Total Rose no
	one marked dealt with), `paid_by_hand_unsettled` (those of them whose order a
	person paid in full, which the sweep couldn't ask the processor about yet: integrations off, the shop or the
	processor not answering), `total_rose` and `refunded` (Payment Confirmations whose flag, alone or both at
	once, no one marked dealt with). Each has its `count`, the `names`, and the `route` and `route_options` of
	the list that shows them.
	"""
	check_read_permissions()
	return {state: get_state(state) for state in STATES}


def check_read_permissions() -> None:
	frappe.has_permission(CONFIRMATION, "read", throw=True)
	frappe.has_permission("Sales Order", "read", throw=True)


def get_card(state: str) -> dict:
	check_read_permissions()
	found = get_state(state)
	return {
		"value": found["count"],
		"fieldtype": "Int",
		"route": found["route"],
		"route_options": found["route_options"],
	}


@frappe.whitelist()
def get_uninvoiced_orders_card(filters: str | dict | list | None = None) -> dict:
	"""
	Number Card (Custom): the Sales Orders paid by the app and still not invoiced, which opens them
	"""
	return get_card(UNINVOICED)


@frappe.whitelist()
def get_risen_totals_card(filters: str | dict | list | None = None) -> dict:
	"""
	Number Card (Custom): the payments booked whose order's total rose since, which opens them
	"""
	return get_card("total_rose")


@frappe.whitelist()
def get_payments_to_review_card(filters: str | dict | list | None = None) -> dict:
	"""
	Number Card (Custom): the payments for a person to review, Needs Review or both refunded and with a total
	that rose since, which opens them
	"""
	return get_card("needs_review")


@frappe.whitelist()
def get_refunds_card(filters: str | dict | list | None = None) -> dict:
	"""
	Number Card (Custom): the payments booked that the processor says were refunded, which opens them
	"""
	return get_card("refunded")
