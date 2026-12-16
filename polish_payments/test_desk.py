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
