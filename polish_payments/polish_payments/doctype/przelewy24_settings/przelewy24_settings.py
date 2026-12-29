# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from woocommerce_conduit.integrations import integrations_live

from polish_payments.live import get_off_message
from polish_payments.payment_methods import make_clearing_accounts, validate_mode_of_payment_not_picked
from polish_payments.przelewy24.client import SERVICE, Przelewy24Client, Przelewy24Error


class Przelewy24Settings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		enabled: DF.Check
		log_all_requests: DF.Check
		merchant_id: DF.Data | None
		mode_of_payment: DF.Link | None
		pos_id: DF.Data | None
		report_key: DF.Password | None
	# end: auto-generated types

	def validate(self):
		validate_mode_of_payment_not_picked(self.doctype, self.mode_of_payment)
		if self.enabled:
			self.validate_access()

	def validate_access(self):
		"""
		Przelewy24 must take the credentials before its orders are checked with them. A site that may not call
		real services (a restored or copied one) saves them unchecked, saying so.
		"""
		if not integrations_live():
			frappe.msgprint(
				_("The credentials weren't checked with Przelewy24.") + " " + get_off_message(SERVICE),
				indicator="orange",
				alert=True,
			)
			return
		self.check_access()

	def check_access(self):
		try:
			if Przelewy24Client.from_settings(self).test_access():
				return
		except Przelewy24Error as error:
			frappe.throw(
				_("Przelewy24 couldn't be asked whether it takes the credentials: {0}").format(str(error))
			)
		frappe.throw(_("Przelewy24 doesn't take this POS ID and report key"))

	def on_update(self):
		# A Mode of Payment picked since gets its clearing account in each company of a shop
		make_clearing_accounts()
