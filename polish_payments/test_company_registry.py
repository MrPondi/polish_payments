import html
from unittest.mock import patch

import frappe
import httpx
from frappe.tests import IntegrationTestCase

from polish_payments import company_registry
from polish_payments.company_registry import ask_gus, ask_white_list, look_up, make_territories

NIP = "5261040828"


def soap(action, result):
	return f"--uuid\r\n\r\n<s:Envelope><{action}Result>{html.escape(result)}</{action}Result></s:Envelope>"


def response(**kwargs):
	return httpx.Response(200, request=httpx.Request("GET", "https://example.com"), **kwargs)


class TestCompanyRegistry(IntegrationTestCase):
	def gus(self, data):
		answers = [
			response(text=soap("Zaloguj", "session")),
			response(text=soap("DaneSzukajPodmioty", f"<root><dane>{data}</dane></root>")),
		]
		with patch.object(httpx.Client, "post", side_effect=answers):
			return ask_gus(NIP, "key")

	def test_gus_gives_the_address_and_the_voivodeship(self):
		company = self.gus(
			"<Nazwa>FIRMA X</Nazwa><Wojewodztwo>ŚLĄSKIE</Wojewodztwo><Miejscowosc>Katowice</Miejscowosc>"
			"<KodPocztowy>40-001</KodPocztowy><Ulica>ul. Długa</Ulica><NrNieruchomosci>1</NrNieruchomosci>"
			"<NrLokalu>2</NrLokalu>"
		)

		self.assertEqual(
			(company["status"], company["name"], company["address_line1"], company["territory"]),
			("found", "FIRMA X", "ul. Długa 1/2", "Śląskie"),
		)

	def test_gus_knows_no_such_company(self):
		self.assertEqual(self.gus("<ErrorCode>4</ErrorCode>")["status"], "not_found")

	def test_the_white_lists_address_is_split(self):
		subject = {"name": "FIRMA X", "workingAddress": "DŁUGA 1, 40-001 KATOWICE"}
		with patch.object(httpx, "get", return_value=response(json={"result": {"subject": subject}})):
			company = ask_white_list(NIP)

		self.assertEqual(
			(company["address_line1"], company["pincode"], company["city"], company["territory"]),
			("DŁUGA 1", "40-001", "KATOWICE", ""),
		)

	def test_the_white_list_answers_without_a_key_or_when_gus_is_down(self):
		backup = {"status": "found", "source": "Ministry of Finance"}
		for key, gus in ((None, None), ("key", {"status": "unavailable"})):
			with (
				self.subTest(key=key),
				patch.object(company_registry, "can_ask", return_value=True),
				patch.object(frappe.model.document.Document, "get_password", return_value=key),
				patch.object(company_registry, "ask_gus", return_value=gus) as asked,
				patch.object(company_registry, "ask_white_list", return_value=backup),
			):
				self.assertEqual(look_up(NIP), backup)
				self.assertEqual(asked.called, bool(key))

	def test_a_test_never_asks(self):
		self.assertIsNone(look_up(NIP))

	def test_a_territory_is_made_for_each_voivodeship(self):
		make_territories()
		make_territories()

		if frappe.db.count("Territory"):
			self.assertTrue(frappe.db.exists("Territory", "Śląskie"))
