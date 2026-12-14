"""
The app's rules for every Sales Invoice: dated when it is submitted, not when it was drafted or paid (invoices
haven't been backdated since KSeF started), and, while the switch is on, a consumer's made only once its fiscal
receipt has printed.
"""

import frappe
from erpnext.accounts.party import get_due_date
from frappe import _
from frappe.utils import cint, cstr, getdate, now_datetime

from polish_payments.custom_fields import NOT_REQUIRED, PENDING
from polish_payments.payment_methods import SETTINGS


def date_when_submitted(doc, method=None) -> None:
	"""
	Sales Invoice before_validate, on submit: untick Edit Posting Date and Time, so ERPNext's own
	`validate_posting_time` dates it now. It runs before ERPNext's `validate`, which works the due dates and
	payment schedule out from the posting date (a `validate` hook would run after it), so a draft of an earlier
	day gets them moved here, as ERPNext refuses a due date before the posting date.

	Left alone: the WooCommerce Order Import's invoices, which conduit dates when the old orders it imports
	were paid, for lookup; a Data Import's; and opening invoices, which are dated on purpose.
	"""
	if getattr(doc, "_action", None) != "submit":
		return
	if frappe.flags.woocommerce_order_import or frappe.flags.in_import or doc.get("is_opening") == "Yes":
		return
	now = now_datetime()
	doc.set_posting_time = 0
	doc.posting_date = now.date()
	doc.posting_time = now.strftime("%H:%M:%S.%f")
	if is_due_before(doc, doc.posting_date):
		doc.due_date = get_due_date(
			doc.posting_date,
			"Customer",
			doc.customer,
			doc.company,
			template_name=doc.get("payment_terms_template"),
		)
		# ERPNext makes the schedule again from the posting date
		doc.payment_schedule = []


def is_due_before(doc, posting_date) -> bool:
	due_dates = [doc.get("due_date"), *(row.due_date for row in doc.get("payment_schedule") or [])]
	return any(due_date and getdate(due_date) < getdate(posting_date) for due_date in due_dates)


# Polish Payments Settings' switch: "Print Fiscal Receipts Before Consumer Invoices"
RECEIPT_SWITCH = "print_receipts_before_invoices"
RECEIPT_SWITCH_LABEL = "Print Fiscal Receipts Before Consumer Invoices"


def print_receipts_before_invoices() -> bool:
	return bool(cint(frappe.db.get_single_value(SETTINGS, RECEIPT_SWITCH)))


def is_consumer(tax_id: str | None) -> bool:
	"""
	A buyer without a NIP: in Polish law an invoice without the buyer's NIP is not a company's
	"""
	return not cstr(tax_id).strip()


def needs_receipt(invoice) -> bool:
	"""
	Whether an invoice is a consumer's that is made only once its fiscal receipt has printed: while the switch
	is on, one without the buyer's NIP that isn't a return. conduit's WooCommerce Order Import makes the
	invoices of the orders another program invoiced and printed, so its own skip the printing.
	"""
	return (
		print_receipts_before_invoices()
		and is_consumer(invoice.get("tax_id"))
		and not invoice.get("is_return")
		and not frappe.flags.woocommerce_order_import
	)


def set_fiscal_status(doc, method=None) -> None:
	"""
	Sales Invoice validate: Pending for a draft that needs its receipt, nothing for another draft, and Not
	Required for one submitted without (the buyer has a NIP, a return, or the switch is off). A status the
	printing set (Printed, Uncertain, Failed), or Not Required set before, is kept.
	"""
	if doc.get("fiscal_status") not in (None, "", PENDING) or getattr(doc, "_action", None) not in (
		"save",
		"submit",
	):
		return
	if needs_receipt(doc):
		doc.fiscal_status = PENDING
	elif doc._action == "submit":
		doc.fiscal_status = NOT_REQUIRED
	else:
		doc.fiscal_status = None


def refuse_consumer_invoice_without_receipt(doc, method=None) -> None:
	"""
	Sales Invoice before_submit: while the switch is on, a consumer's invoice is made only once its fiscal
	receipt has printed. Printing, through a fiscal printer app's `fiscal_printer` hook, isn't built yet, so
	until it is such an invoice can't be submitted at all.
	"""
	if not needs_receipt(doc):
		return
	label = _(RECEIPT_SWITCH_LABEL)
	if not frappe.get_hooks("fiscal_printer"):
		frappe.throw(
			_(
				"{0} has no buyer's NIP, so it is submitted only once its fiscal receipt has printed, and no fiscal printer app is installed. Turn off {1} in Polish Payments Settings, or install the printer's app."
			).format(doc.name, frappe.bold(label)),
			title=_("No fiscal printer"),
		)
	frappe.throw(
		_(
			"{0} has no buyer's NIP, so it is submitted only once its fiscal receipt has printed, which Polish Payments can't do yet. Turn off {1} in Polish Payments Settings meanwhile."
		).format(doc.name, frappe.bold(label)),
		title=_("Fiscal receipt not printed"),
	)
