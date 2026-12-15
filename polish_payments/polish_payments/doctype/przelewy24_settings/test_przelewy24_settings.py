# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import cint

from polish_payments.install import set_up
from polish_payments.payment_methods import BANK_TRANSFER, PRZELEWY24, get_mode_of_payment_account
from polish_payments.przelewy24.client import Przelewy24Client, Przelewy24Error
from polish_payments.tests.fixtures import ABBR, COMPANY, make_server, set_integrations_live

IGNORE_TEST_RECORD_DEPENDENCIES = ["Mode of Payment"]


class TestPrzelewy24Settings(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("przelewy24_settings_test")
		self.addCleanup(frappe.db.rollback, save_point="przelewy24_settings_test")
		set_up()
		set_integrations_live(self)
		# The site's own settings may be enabled, with real credentials: each test starts from disabled ones
		frappe.db.set_single_value("Przelewy24 Settings", "enabled", 0)
		self.settings = frappe.get_doc("Przelewy24 Settings")

	def test_it_is_preset_to_the_mode_of_payment_made_and_disabled(self):
		self.assertEqual(self.settings.mode_of_payment, PRZELEWY24)
		self.assertFalse(cint(frappe.get_meta("Przelewy24 Settings").get_field("enabled").default))

	def test_the_bank_transfer_mode_of_payment_can_not_be_picked(self):
		self.settings.mode_of_payment = BANK_TRANSFER
		self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_saving_makes_the_clearing_account_of_a_company_added_since(self):
		make_server()
		frappe.db.delete("Mode of Payment Account", {"parent": PRZELEWY24, "company": COMPANY})
		self.settings.save()
		self.assertEqual(get_mode_of_payment_account(PRZELEWY24, COMPANY), f"Przelewy24 - {ABBR}")

	def test_it_is_enabled_only_with_credentials_przelewy24_takes(self):
		def enable():
			settings = frappe.get_doc("Przelewy24 Settings")
			settings.update({"enabled": 1, "pos_id": "12345", "report_key": "key"})
			settings.save()

		with patch.object(Przelewy24Client, "test_access", return_value=False) as test_access:
			self.assertRaises(frappe.ValidationError, enable)
		test_access.assert_called_once()
		with patch.object(Przelewy24Client, "test_access", side_effect=Przelewy24Error("down")):
			self.assertRaisesRegex(frappe.ValidationError, "down", enable)
		with patch.object(Przelewy24Client, "test_access", return_value=True):
			enable()
		self.assertTrue(frappe.db.get_single_value("Przelewy24 Settings", "enabled"))
		self.assertEqual(frappe.get_doc("Przelewy24 Settings").get_password("report_key"), "key")

	def test_a_site_whose_integrations_are_off_saves_them_unchecked_saying_so(self):
		set_integrations_live(self, False)
		settings = frappe.get_doc("Przelewy24 Settings")
		settings.update({"enabled": 1, "pos_id": "12345", "report_key": "key"})
		with (
			patch.object(Przelewy24Client, "test_access") as test_access,
			patch.object(frappe, "msgprint") as said,
		):
			settings.save()
		test_access.assert_not_called()
		self.assertIn("integrations_live", said.call_args.args[0])
		self.assertTrue(frappe.db.get_single_value("Przelewy24 Settings", "enabled"))

	def test_a_disabled_one_asks_nothing(self):
		with patch.object(Przelewy24Client, "test_access") as test_access:
			self.settings.save()
		test_access.assert_not_called()

	def test_a_test_that_forgot_to_mock_przelewy24_does_not_reach_it(self):
		self.assertRaisesRegex(
			Przelewy24Error, "Tests must not call", Przelewy24Client("12345", "key").test_access
		)
