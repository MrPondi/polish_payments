# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from polish_payments.payment_methods import make_clearing_accounts, validate_mode_of_payment_not_picked


class Przelewy24Settings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		enabled: DF.Check
		merchant_id: DF.Data | None
		mode_of_payment: DF.Link | None
		pos_id: DF.Data | None
		report_key: DF.Password | None
		sandbox: DF.Check
	# end: auto-generated types

	def validate(self):
		validate_mode_of_payment_not_picked(self.doctype, self.mode_of_payment)

	def on_update(self):
		# A Mode of Payment picked since gets its clearing account in each company of a shop
		make_clearing_accounts()
