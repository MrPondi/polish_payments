# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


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
		last_checked: DF.Datetime | None
		message: DF.SmallText | None
		paid_at: DF.Datetime | None
		payment_entry: DF.Link | None
		processor: DF.Literal["Przelewy24"]
		processor_status: DF.Data | None
		sales_order: DF.Link
		status: DF.Literal["Waiting", "Booked", "Refused", "Needs Review"]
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
