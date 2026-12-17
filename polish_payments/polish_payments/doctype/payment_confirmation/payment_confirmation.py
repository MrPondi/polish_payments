# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class PaymentConfirmation(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amount: DF.Currency
		currency: DF.Link | None
		customer: DF.Link | None
		details: DF.Code | None
		external_id: DF.Data | None
		fee: DF.Currency
		issue: DF.Literal["", "Total Rose", "Refunded", "Refunded and Total Rose", "Request Failed"]
		issue_checked_on: DF.Datetime | None
		issue_message: DF.SmallText | None
		last_checked: DF.Datetime | None
		message: DF.SmallText | None
		paid_at: DF.Datetime | None
		payment_entry: DF.Link | None
		processor: DF.Literal["Przelewy24"]
		processor_status: DF.Data | None
		refund_checked_on: DF.Datetime | None
		refund_message: DF.SmallText | None
		sales_order: DF.Link
		status: DF.Literal["Waiting", "Booked", "Paid by Hand", "Refused", "Needs Review", "Order Cancelled"]
		woocommerce_id: DF.Data | None
		woocommerce_server: DF.Link | None
	# end: auto-generated types

	"""
	What a processor last said about the payment of a Sales Order: one per Sales Order and processor
	transaction. Only the checks make them (`tasks/check_payments.py`).
	"""

	def validate(self):
		self.validate_external_id()

	def validate_external_id(self):
		"""
		One per transaction of a processor
		"""
		if not self.external_id:
			return
		other = frappe.db.exists(
			"Payment Confirmation",
			{"processor": self.processor, "external_id": self.external_id, "name": ["!=", self.name]},
		)
		if other:
			frappe.throw(
				_("{0}'s transaction {1} has its Payment Confirmation already: {2}").format(
					self.processor, self.external_id, other
				)
			)


@frappe.whitelist(methods=["POST"])
def mark_issue_checked(name: str) -> None:
	"""
	A person settled the issue found on a confirmation (a total that rose, a refund, a request the processor
	refused): it leaves the lists of what waits for a person, and an order whose request failed is asked about
	again by the hourly check. Only a new issue puts it back.
	"""
	from polish_payments.tasks.sweep import REFUND_ISSUES

	doc = frappe.get_doc("Payment Confirmation", name)
	doc.check_permission("read")
	frappe.has_permission("Payment Entry", "create", throw=True)
	if not doc.issue:
		frappe.throw(_("Payment Confirmation {0} has no issue").format(name))
	doc.issue_checked_on = now_datetime()
	# The refund stays dealt with, whatever a risen total beside it does, until a new one
	if doc.issue in REFUND_ISSUES and not doc.refund_checked_on:
		doc.refund_checked_on = doc.issue_checked_on
	doc.flags.ignore_permissions = True
	doc.save()
