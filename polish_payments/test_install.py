from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_taxes_and_charges_template.sales_taxes_and_charges_template import (
	SalesTaxesandChargesTemplate,
)
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe.tests import IntegrationTestCase
from frappe.utils import fmt_money, today

from polish_payments.booking import book_advance_payment
from polish_payments.install import (
	FRAPPES_POLISH_NUMBER_FORMAT,
	INVOICE_DEFAULTS,
	POLISH_NUMBER_FORMAT,
	before_install,
	disable_rounded_total,
	enable_proformas,
	format_polish_amounts,
	include_vat_in_shop_prices,
	set_invoice_defaults,
	set_settings_defaults,
	set_up,
)
from polish_payments.payment_methods import (
	BANK_TRANSFER,
	PRZELEWY24,
	SETTINGS,
	get_mode_of_payment_account,
	make_clearing_accounts,
	make_modes_of_payment,
)
from polish_payments.processors import PROCESSORS
from polish_payments.tests.fixtures import ABBR, COMPANY, SERVER, make_sales_order, make_server


class TestModesOfPayment(IntegrationTestCase):
	def test_the_missing_ones_are_made_plain_of_type_bank(self):
		for name in (BANK_TRANSFER, PRZELEWY24):
			frappe.db.delete("Mode of Payment Account", {"parent": name})
			frappe.db.delete("Mode of Payment", name)
		make_modes_of_payment()
		for name in (BANK_TRANSFER, PRZELEWY24):
			with self.subTest(name=name):
				self.assertEqual(
					frappe.db.get_value("Mode of Payment", name, ["type", "enabled"]), ("Bank", 1)
				)

	def test_they_are_made_before_the_settings_are_first_saved(self):
		# A fresh site has none, and Frappe saves each settings doctype with its defaults, which link to them,
		# before after_install
		for name in (BANK_TRANSFER, PRZELEWY24):
			frappe.db.delete("Mode of Payment Account", {"parent": name})
			frappe.db.delete("Mode of Payment", name)
		singles = (SETTINGS, *(processor.settings_doctype for processor in PROCESSORS))
		self.assertTrue(any(frappe.new_doc(doctype).get_invalid_links()[0] for doctype in singles))
		before_install()
		for doctype in singles:
			with self.subTest(doctype=doctype):
				self.assertEqual(frappe.new_doc(doctype).get_invalid_links(), ([], []))

	def test_one_a_person_changed_is_kept(self):
		make_modes_of_payment()
		frappe.db.set_value("Mode of Payment", PRZELEWY24, "type", "Cash")
		make_modes_of_payment()
		self.assertEqual(frappe.db.get_value("Mode of Payment", PRZELEWY24, "type"), "Cash")


class TestClearingAccounts(IntegrationTestCase):
	def setUp(self):
		make_modes_of_payment()
		set_settings_defaults("Przelewy24 Settings")
		make_server()
		frappe.db.delete("Mode of Payment Account", {"parent": PRZELEWY24, "company": COMPANY})

	def test_each_shop_company_gets_one_of_type_bank_in_its_bank_accounts(self):
		make_clearing_accounts()
		account = get_mode_of_payment_account(PRZELEWY24, COMPANY)
		self.assertEqual(account, f"Przelewy24 - {ABBR}")
		self.assertEqual(
			frappe.db.get_value("Account", account, ["account_type", "parent_account", "account_currency"]),
			("Bank", f"Bank Accounts - {ABBR}", "PLN"),
		)

	def test_running_again_changes_nothing(self):
		make_clearing_accounts()
		make_clearing_accounts()
		self.assertEqual(
			frappe.db.count("Mode of Payment Account", {"parent": PRZELEWY24, "company": COMPANY}), 1
		)
		self.assertEqual(frappe.db.count("Account", {"company": COMPANY, "account_name": "Przelewy24"}), 1)

	def test_an_account_a_person_set_is_kept(self):
		cash = frappe.db.get_value("Account", {"company": COMPANY, "account_type": "Cash", "is_group": 0})
		doc = frappe.get_doc("Mode of Payment", PRZELEWY24)
		doc.append("accounts", {"company": COMPANY, "default_account": cash})
		doc.save()
		make_clearing_accounts()
		self.assertEqual(get_mode_of_payment_account(PRZELEWY24, COMPANY), cash)
		self.assertFalse(frappe.db.exists("Account", {"company": COMPANY, "account_name": "Przelewy24"}))

	def test_an_account_of_that_name_is_taken_as_it_is(self):
		existing = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "Przelewy24",
				"parent_account": f"Bank Accounts - {ABBR}",
				"company": COMPANY,
				"account_type": "Bank",
			}
		).insert()
		make_clearing_accounts()
		self.assertEqual(get_mode_of_payment_account(PRZELEWY24, COMPANY), existing.name)

	def test_the_mode_of_payment_the_settings_picked_gets_it(self):
		frappe.db.set_single_value("Przelewy24 Settings", "mode_of_payment", "Credit Card")
		frappe.db.delete("Mode of Payment Account", {"parent": "Credit Card", "company": COMPANY})
		make_clearing_accounts()
		self.assertEqual(get_mode_of_payment_account("Credit Card", COMPANY), f"Przelewy24 - {ABBR}")
		self.assertFalse(get_mode_of_payment_account(PRZELEWY24, COMPANY))


class TestSettingsDefaults(IntegrationTestCase):
	def test_a_field_never_stored_gets_its_default(self):
		frappe.db.delete("Singles", {"doctype": SETTINGS})
		set_settings_defaults(SETTINGS)
		self.assertEqual(
			frappe.db.get_singles_dict(SETTINGS),
			{
				"bank_transfer_mode_of_payment": BANK_TRANSFER,
				"print_receipts_before_invoices": "0",
				"email_customers": "0",
				"lookback_days": "60",
				"make_proformas": "1",
			},
		)

	def test_a_field_a_person_emptied_stays_empty(self):
		set_settings_defaults(SETTINGS)
		frappe.db.set_single_value(SETTINGS, "bank_transfer_mode_of_payment", None)
		set_settings_defaults(SETTINGS)
		self.assertFalse(frappe.db.get_single_value(SETTINGS, "bank_transfer_mode_of_payment"))

	def test_emailing_customers_is_off_and_proformas_on_by_default(self):
		frappe.db.delete("Singles", {"doctype": SETTINGS})
		set_up()
		self.assertFalse(frappe.db.get_single_value(SETTINGS, "email_customers"))
		self.assertTrue(frappe.db.get_single_value(SETTINGS, "make_proformas"))
		self.assertEqual(frappe.db.get_single_value("Przelewy24 Settings", "mode_of_payment"), PRZELEWY24)


class TestProformas(IntegrationTestCase):
	def test_selling_settings_enable_them(self):
		frappe.db.set_single_value("Selling Settings", "enable_proforma_invoice", 0)
		enable_proformas()
		self.assertTrue(frappe.db.get_single_value("Selling Settings", "enable_proforma_invoice"))


class TestShopInvoiceSetup(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("shop_invoice_setup")

	def tearDown(self):
		frappe.db.rollback(save_point="shop_invoice_setup")
		# The rollback undoes the Property Setters and defaults, not what Frappe cached of them
		frappe.clear_cache()

	def test_rounded_total_is_disabled_for_the_selling_documents(self):
		frappe.db.set_single_value("Global Defaults", "disable_rounded_total", 0)
		disable_rounded_total()
		self.assertTrue(frappe.db.get_single_value("Global Defaults", "disable_rounded_total"))
		self.assertEqual(
			frappe.db.get_value("Property Setter", "Sales Order-disable_rounded_total-default", "value"), "1"
		)

	def test_before_the_setup_wizard_it_is_only_stored(self):
		# Global Defaults can't be saved without a default currency; the wizard's save applies it
		frappe.db.set_single_value("Global Defaults", {"disable_rounded_total": 0, "default_currency": None})
		disable_rounded_total()
		self.assertTrue(frappe.db.get_single_value("Global Defaults", "disable_rounded_total"))

	def test_the_shops_vat_rows_include_the_vat_in_the_prices(self):
		template = self.make_template()
		include_vat_in_shop_prices()
		self.assertEqual(self.get_rows(template), [("On Net Total", 1), ("Actual", 0)])

	def test_a_template_erpnext_refuses_is_logged_and_kept(self):
		template = self.make_template()
		with (
			patch.object(SalesTaxesandChargesTemplate, "validate", side_effect=frappe.ValidationError),
			patch("frappe.log_error") as log_error,
		):
			include_vat_in_shop_prices()
		log_error.assert_called_once()
		self.assertEqual(self.get_rows(template), [("On Net Total", 0), ("Actual", 0)])

	def test_a_new_invoice_takes_the_payments_allocated_to_its_order(self):
		frappe.db.delete(
			"Property Setter",
			{
				"doc_type": "Sales Invoice",
				"field_name": ["in", list(INVOICE_DEFAULTS)],
				"property": "default",
			},
		)
		set_invoice_defaults()
		make_modes_of_payment()
		set_settings_defaults("Przelewy24 Settings")
		make_server()
		make_clearing_accounts()
		account = get_mode_of_payment_account(PRZELEWY24, COMPANY)
		sales_order = make_sales_order(woocommerce_id=7101)
		payment = book_advance_payment(
			sales_order,
			mode_of_payment=PRZELEWY24,
			amount=sales_order.grand_total,
			paid_on=today(),
			reference_no="TEST-ADVANCE-7101",
		)
		# A payment of the Customer's allocated to no order, as the surplus of one above its order would be
		other = make_sales_order(woocommerce_id=7102)
		unallocated = get_payment_entry("Sales Order", other.name, party_amount=100, bank_account=account)
		unallocated.references = []
		unallocated.reference_no = "TEST-UNALLOCATED-7102"
		unallocated.reference_date = today()
		unallocated.insert().submit()

		invoice = make_sales_invoice(sales_order.name)
		self.assertEqual(
			[(row.reference_name, row.allocated_amount) for row in invoice.advances],
			[(payment.name, sales_order.grand_total)],
		)

	def make_template(self) -> str:
		"""
		A tax template of the company with its VAT not included, the template of the shop
		"""
		make_server()
		tax_account = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_type": "Tax", "is_group": 0}
		) or (
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "_Test VAT",
					"parent_account": f"Duties and Taxes - {ABBR}",
					"company": COMPANY,
					"account_type": "Tax",
				}
			)
			.insert()
			.name
		)
		template = frappe.get_doc(
			{
				"doctype": "Sales Taxes and Charges Template",
				"title": "_Test Polish Payments VAT",
				"company": COMPANY,
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": tax_account,
						"description": "VAT",
						"rate": 23,
					},
					{
						"charge_type": "Actual",
						"account_head": tax_account,
						"description": "A charge",
						"tax_amount": 10,
					},
				],
			}
		).insert()
		frappe.db.set_value("WooCommerce Server", SERVER, "sales_taxes_and_charges_template", template.name)
		return template.name

	def get_rows(self, template: str) -> list[tuple[str, int]]:
		rows = frappe.get_all(
			"Sales Taxes and Charges",
			filters={"parent": template, "parenttype": "Sales Taxes and Charges Template"},
			fields=["charge_type", "included_in_print_rate"],
			order_by="idx",
		)
		return [(row.charge_type, row.included_in_print_rate) for row in rows]


class TestPolishAmounts(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("polish_amounts")
		self.addCleanup(frappe.db.rollback, save_point="polish_amounts")
		self.addCleanup(frappe.clear_cache)
		self.country = frappe.db.get_single_value("System Settings", "country")
		self.number_format = frappe.db.get_default("number_format")
		self.addCleanup(lambda: frappe.db.set_default("number_format", self.number_format))

	def set_formats(self, number_format, pln_format, symbol_on_right=0):
		frappe.db.set_single_value("System Settings", {"country": "Poland", "number_format": number_format})
		frappe.db.set_default("number_format", number_format)
		frappe.db.set_value(
			"Currency", "PLN", {"number_format": pln_format, "symbol_on_right": symbol_on_right}
		)
		frappe.clear_cache()

	def test_frappes_format_for_poland_becomes_how_polish_documents_write_amounts(self):
		self.set_formats(FRAPPES_POLISH_NUMBER_FORMAT, FRAPPES_POLISH_NUMBER_FORMAT)
		format_polish_amounts()
		frappe.clear_cache()
		self.assertEqual(frappe.db.get_single_value("System Settings", "number_format"), POLISH_NUMBER_FORMAT)
		self.assertEqual(
			frappe.db.get_value("Currency", "PLN", ["number_format", "symbol_on_right"]),
			(POLISH_NUMBER_FORMAT, 1),
		)
		self.assertEqual(fmt_money(6699, precision=2, currency="PLN"), "6 699,00 zł")

	def test_a_format_a_person_chose_stays(self):
		self.set_formats("#,###.##", "#,###.##", symbol_on_right=1)
		format_polish_amounts()
		self.assertEqual(frappe.db.get_single_value("System Settings", "number_format"), "#,###.##")
		self.assertEqual(frappe.db.get_value("Currency", "PLN", "number_format"), "#,###.##")


class TestRenameReceiptSwitch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("rename_receipt_switch")
		self.addCleanup(frappe.db.rollback, save_point="rename_receipt_switch")

	def test_the_switchs_value_carries_over(self):
		from polish_payments.patches import rename_receipt_switch

		frappe.db.delete("Singles", {"doctype": SETTINGS, "field": rename_receipt_switch.NEW})
		frappe.db.sql(
			"insert into tabSingles (doctype, field, value) values (%s, %s, %s)",
			(SETTINGS, rename_receipt_switch.OLD, "1"),
		)
		rename_receipt_switch.execute()
		stored = frappe.db.get_singles_dict(SETTINGS)
		self.assertEqual(stored.get(rename_receipt_switch.NEW), "1")
		self.assertNotIn(rename_receipt_switch.OLD, stored)
