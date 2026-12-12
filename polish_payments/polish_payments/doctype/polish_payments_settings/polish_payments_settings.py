# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cstr

from polish_payments.payment_methods import validate_mode_of_payment_not_picked
from polish_payments.processors import PROCESSORS

# The gateway that WooCommerce itself has for bank transfers
BANK_TRANSFER_GATEWAYS = ("bacs",)


class PolishPaymentsSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from polish_payments.polish_payments.doctype.polish_payments_method.polish_payments_method import (
			PolishPaymentsMethod,
		)

		bank_transfer_mode_of_payment: DF.Link | None
		email_customers: DF.Check
		lookback_days: DF.Int
		make_proformas: DF.Check
		payment_method_map: DF.Table[PolishPaymentsMethod]
	# end: auto-generated types

	def validate(self):
		self.validate_payment_method_map()
		validate_mode_of_payment_not_picked(self.doctype, self.bank_transfer_mode_of_payment)

	def validate_payment_method_map(self):
		"""
		One row per gateway of a shop, kept by its id as WooCommerce has it on an order
		"""
		seen = {}
		for row in self.payment_method_map:
			row.payment_method = cstr(row.payment_method).strip()
			key = (row.woocommerce_server, row.payment_method)
			if key in seen:
				frappe.throw(
					_("Row {0}: payment method {1} of {2} is mapped in row {3} already").format(
						row.idx,
						frappe.bold(row.payment_method),
						frappe.bold(row.woocommerce_server),
						seen[key],
					)
				)
			seen[key] = row.idx

	@frappe.whitelist()
	def get_missing_payment_method_rows(self) -> dict:
		"""
		The gateways of the enabled shops that the map lacks, for the form to add, each with the Mode of Payment
		of the handling it usually gets, and why a shop couldn't be read if it couldn't. The shops are read
		through woocommerce_conduit, with its own keys.
		"""
		self.check_permission("write")
		existing = {
			(row.woocommerce_server, cstr(row.payment_method).strip()) for row in self.payment_method_map
		}
		suggested = self.get_suggested_modes_of_payment()
		rows, errors = [], []
		for server in frappe.get_all(
			"WooCommerce Server", filters={"enabled": 1}, pluck="name", order_by="name"
		):
			methods, error = frappe.get_doc("WooCommerce Server", server).fetch_payment_methods()
			if error:
				errors.append(f"{server}: {error}")
			for method, title in methods.items():
				method = cstr(method).strip()
				if not method or (server, method) in existing:
					continue
				rows.append(
					{
						"woocommerce_server": server,
						"payment_method": method,
						"payment_method_title": title or method,
						"mode_of_payment": suggested.get(method),
					}
				)
		return {"rows": rows, "errors": errors}

	def get_suggested_modes_of_payment(self) -> dict[str, str]:
		"""
		The Mode of Payment of the gateways whose handling is known from their id alone: WooCommerce's bank
		transfer, and each processor's own plugin
		"""
		suggested = dict.fromkeys(BANK_TRANSFER_GATEWAYS, self.bank_transfer_mode_of_payment)
		for processor in PROCESSORS:
			suggested.update(dict.fromkeys(processor.gateways, processor.get_mode_of_payment()))
		return {gateway: mode for gateway, mode in suggested.items() if mode}
