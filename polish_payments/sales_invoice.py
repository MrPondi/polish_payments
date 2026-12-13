"""
Every Sales Invoice is dated when it is submitted, not when it was drafted or paid: invoices haven't been
backdated since KSeF started.
"""

import frappe
from erpnext.accounts.party import get_due_date
from frappe.utils import getdate, now_datetime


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
