import frappe
from frappe.tests import IntegrationTestCase

from polish_payments.install import before_install, enable_proformas, set_settings_defaults, set_up
from polish_payments.payment_methods import (
	BANK_TRANSFER,
	PRZELEWY24,
	SETTINGS,
	get_mode_of_payment_account,
	make_clearing_accounts,
	make_modes_of_payment,
)
from polish_payments.processors import PROCESSORS
from polish_payments.tests.fixtures import ABBR, COMPANY, make_server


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
