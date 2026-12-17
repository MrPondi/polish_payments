import json

import frappe
from frappe.desk.doctype.number_card.number_card import get_result
from frappe.tests import IntegrationTestCase

from polish_payments import hooks

WORKSPACE = "Polish Payments"


class TestWorkspace(IntegrationTestCase):
	def test_the_app_opens_on_its_workspace(self):
		self.assertEqual(hooks.app_home, "/desk/" + frappe.scrub(WORKSPACE).replace("_", "-"))
		self.assertEqual(hooks.add_to_apps_screen[0]["route"], hooks.app_home)
		self.assertTrue(frappe.db.get_value("Workspace", WORKSPACE, "public"))

	def test_every_block_has_its_row(self):
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		rows = {
			"number_card": {row.number_card_name for row in workspace.number_cards},
			"shortcut": {row.label for row in workspace.shortcuts},
			"card": {row.label for row in workspace.links if row.type == "Card Break"},
		}
		blocks = {kind: set() for kind in rows}
		for block in json.loads(workspace.content):
			if block["type"] in blocks:
				blocks[block["type"]].add(block["data"][f"{block['type']}_name"])
		self.assertEqual(blocks, rows)

	def test_its_links_lead_somewhere(self):
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		sidebar = frappe.get_doc("Sidebar", WORKSPACE)
		links = [(row.link_type, row.link_to) for row in workspace.links if row.type == "Link"]
		links += [("DocType", row.link_to) for row in workspace.shortcuts]
		links += [(row.link_type, row.link_to) for row in sidebar.items if row.type == "Link"]
		links += [("Number Card", row.number_card_name) for row in workspace.number_cards]
		for link_type, link_to in links:
			with self.subTest(link_to=link_to):
				self.assertTrue(frappe.db.exists(link_type, link_to))

	def test_the_providers_card_has_each_providers_settings(self):
		from polish_payments.processors import PROCESSORS

		workspace = frappe.get_doc("Workspace", WORKSPACE)
		card, providers = None, set()
		for row in workspace.links:
			if row.type == "Card Break":
				card = row.label
			elif card == "Providers":
				providers.add(row.link_to)
		self.assertEqual(providers, {processor.settings_doctype for processor in PROCESSORS})

	def test_integration_requests_are_the_providers(self):
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		sidebar = frappe.get_doc("Sidebar", WORKSPACE)
		filters = [["Integration Request", "integration_request_service", "=", "Przelewy24"]]
		for row in [*workspace.shortcuts, *sidebar.items]:
			if row.link_to == "Integration Request":
				with self.subTest(row=row.doctype):
					self.assertEqual(json.loads(row.get("stats_filter") or row.get("filters")), filters)


class TestPaymentCards(IntegrationTestCase):
	def count(self, card_name) -> int:
		card = frappe.get_doc("Number Card", card_name)
		if card.type == "Custom":
			return int(frappe.get_attr(card.method)()["value"])
		return int(get_result(card.as_dict(), card.filters_json))

	def add_confirmation(self, status, fee=0):
		frappe.get_doc(
			{
				"doctype": "Payment Confirmation",
				"name": frappe.generate_hash(length=12),
				"status": status,
				"fee": fee,
			}
		).db_insert()

	def test_they_count_the_confirmations_for_a_person(self):
		frappe.db.savepoint("payment_cards")
		try:
			before = {card: self.count(card) for card in ("Payments to Review", "Refused Payments")}
			for status in ("Needs Review", "Needs Review", "Refused", "Waiting", "Booked"):
				self.add_confirmation(status)
			self.assertEqual(self.count("Payments to Review"), before["Payments to Review"] + 2)
			self.assertEqual(self.count("Refused Payments"), before["Refused Payments"] + 1)
		finally:
			frappe.db.rollback(save_point="payment_cards")

	def test_processor_fees_add_up_what_the_processors_kept_of_the_booked_payments(self):
		frappe.db.savepoint("payment_cards")
		try:
			card = frappe.get_doc("Number Card", "Processor Fees")
			before = float(get_result(card.as_dict(), card.filters_json) or 0)
			for status, fee in (
				("Booked", 85.73),
				("Booked", 131.52),
				("Paid by Hand", 12.5),
				("Needs Review", 19.67),
				("Waiting", 0),
			):
				self.add_confirmation(status, fee)
			after = float(get_result(card.as_dict(), card.filters_json) or 0)
			self.assertAlmostEqual(after - before, 229.75)
		finally:
			frappe.db.rollback(save_point="payment_cards")


class TestCardsForStaff(IntegrationTestCase):
	"""
	A user who isn't a System Manager sees a Number Card only when they can read its doctype (Frappe's
	`number_card.has_permission`), and the workspace leaves the others out: a Custom card names the doctype its
	method needs
	"""

	PAYMENT_CARDS = (
		"Payments to Review",
		"Refused Payments",
		"Processor Fees",
		"Paid Orders Not Invoiced",
		"Totals Risen After Payment",
		"Refunds After Booking",
	)

	def make_user(self, *roles) -> str:
		email = f"_test_cards_{frappe.generate_hash(length=6)}@example.com"
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Cards", "send_welcome_email": 0}
		)
		user.flags.no_welcome_mail = True
		user.insert(ignore_permissions=True)
		user.add_roles(*roles)
		return email

	def setUp(self):
		frappe.db.savepoint("cards_for_staff")
		self.addCleanup(frappe.db.rollback, save_point="cards_for_staff")
		self.addCleanup(frappe.set_user, "Administrator")

	def get_cards(self) -> set[str]:
		from frappe.desk.desktop import Workspace

		workspace = Workspace({"name": WORKSPACE, "title": WORKSPACE, "public": 1})
		return {row.number_card_name for row in workspace.get_number_cards()}

	def test_accounts_staff_see_and_count_the_payment_cards(self):
		frappe.set_user(self.make_user("Accounts User"))
		cards = self.get_cards()
		for name in self.PAYMENT_CARDS:
			with self.subTest(card=name):
				self.assertIn(name, cards)
				card = frappe.get_doc("Number Card", name)
				if card.type == "Custom":
					self.assertIn("value", frappe.get_attr(card.method)())
		# Proformas are the Sales staff's
		self.assertNotIn("Unpaid Bank Transfers", cards)

	def test_sales_staff_see_the_unpaid_bank_transfers(self):
		frappe.set_user(self.make_user("Sales User"))
		cards = self.get_cards()
		self.assertIn("Unpaid Bank Transfers", cards)
		self.assertIn(
			"value", frappe.get_attr(frappe.db.get_value("Number Card", "Unpaid Bank Transfers", "method"))()
		)
		self.assertFalse(cards & set(self.PAYMENT_CARDS))
