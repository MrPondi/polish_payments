# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import WooCommerceServer

from polish_payments.install import set_up
from polish_payments.payment_methods import BANK_TRANSFER, PRZELEWY24, SETTINGS, get_mode_of_payment
from polish_payments.tests.fixtures import SERVER, make_server

IGNORE_TEST_RECORD_DEPENDENCIES = ["Mode of Payment", "WooCommerce Server"]


class TestPolishPaymentsSettings(IntegrationTestCase):
	def setUp(self):
		set_up()
		make_server()
		self.settings = frappe.get_doc(SETTINGS)
		self.settings.payment_method_map = []

	def test_the_map_gives_each_gateway_its_mode_of_payment(self):
		self.settings.append(
			"payment_method_map",
			{"woocommerce_server": SERVER, "payment_method": " bacs ", "mode_of_payment": BANK_TRANSFER},
		)
		self.settings.append("payment_method_map", {"woocommerce_server": SERVER, "payment_method": "cod"})
		self.settings.save()
		self.assertEqual(get_mode_of_payment(SERVER, "bacs"), BANK_TRANSFER)
		# A gateway without a Mode of Payment, or without a row, is left alone
		self.assertIsNone(get_mode_of_payment(SERVER, "cod"))
		self.assertIsNone(get_mode_of_payment(SERVER, "przelewy24"))
		self.assertIsNone(get_mode_of_payment("other.example.com", "bacs"))

	def test_a_gateway_is_mapped_once(self):
		for _ in range(2):
			self.settings.append(
				"payment_method_map", {"woocommerce_server": SERVER, "payment_method": "bacs"}
			)
		self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_a_mode_of_payment_is_picked_once(self):
		self.settings.bank_transfer_mode_of_payment = PRZELEWY24
		self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_missing_payment_methods_are_added_from_the_shop_with_their_usual_handling(self):
		self.settings.append(
			"payment_method_map",
			{"woocommerce_server": SERVER, "payment_method": "bacs", "mode_of_payment": "Cash"},
		)
		gateways = {"bacs": "Przelew bankowy", "przelewy24": "Zapłać z Przelewy24", "cod": "Zarezerwuj"}
		with patch.object(WooCommerceServer, "fetch_payment_methods", return_value=(gateways, None)):
			result = self.settings.get_missing_payment_method_rows()
		rows = [row for row in result["rows"] if row["woocommerce_server"] == SERVER]
		self.assertEqual(
			rows,
			[
				{
					"woocommerce_server": SERVER,
					"payment_method": "przelewy24",
					"payment_method_title": "Zapłać z Przelewy24",
					"mode_of_payment": PRZELEWY24,
				},
				{
					"woocommerce_server": SERVER,
					"payment_method": "cod",
					"payment_method_title": "Zarezerwuj",
					"mode_of_payment": None,
				},
			],
		)
		self.assertEqual(result["errors"], [])

	def test_a_shop_that_can_not_be_read_is_named(self):
		with patch.object(
			WooCommerceServer, "fetch_payment_methods", return_value=({}, "WooCommerce returned 401")
		):
			result = self.settings.get_missing_payment_method_rows()
		self.assertIn(f"{SERVER}: WooCommerce returned 401", result["errors"])
