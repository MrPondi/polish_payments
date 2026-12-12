# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from polish_payments.install import set_up
from polish_payments.payment_methods import BANK_TRANSFER, PRZELEWY24, get_mode_of_payment_account
from polish_payments.tests.fixtures import ABBR, COMPANY, make_server

IGNORE_TEST_RECORD_DEPENDENCIES = ["Mode of Payment"]


class TestPrzelewy24Settings(IntegrationTestCase):
	def setUp(self):
		set_up()
		self.settings = frappe.get_doc("Przelewy24 Settings")

	def test_it_is_preset_to_the_mode_of_payment_made_and_disabled(self):
		self.assertEqual(self.settings.mode_of_payment, PRZELEWY24)
		self.assertFalse(frappe.db.get_single_value("Przelewy24 Settings", "enabled"))

	def test_the_bank_transfer_mode_of_payment_can_not_be_picked(self):
		self.settings.mode_of_payment = BANK_TRANSFER
		self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_saving_makes_the_clearing_account_of_a_company_added_since(self):
		make_server()
		frappe.db.delete("Mode of Payment Account", {"parent": PRZELEWY24, "company": COMPANY})
		self.settings.save()
		self.assertEqual(get_mode_of_payment_account(PRZELEWY24, COMPANY), f"Przelewy24 - {ABBR}")
