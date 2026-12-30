"""
Who a Polish NIP belongs to, for woocommerce_conduit (its `woocommerce_company_registry` hook), which turns
Customers into companies and checks a company's order by it. GUS REGON (BIR1) answers while Polish Payments
Settings has its key; without one, or when GUS can't be asked, the Ministry of Finance's VAT white list does,
which gives no province. Never asked from a site whose site config doesn't set `integrations_live`.
"""

import html
import re
from xml.etree import ElementTree

import frappe
import httpx
from frappe.utils import cstr, nowdate
from woocommerce_conduit.integrations import integrations_live

from polish_payments.payment_methods import SETTINGS

GUS_URL = "https://wyszukiwarkaregon.stat.gov.pl/wsBIR/UslugaBIRzewnPubl.svc"
GUS_NAMESPACE = "http://CIS/BIR/PUBL/2014/07"
WHITE_LIST_URL = "https://wykazpodatnikowvat.mf.gov.pl/api/search/nip/{nip}"
TIMEOUT = 15
FOUND, NOT_FOUND, UNAVAILABLE = "found", "not_found", "unavailable"
# GUS's error for no such company
GUS_NOT_FOUND = "4"
# As GUS writes them, in capitals; a Territory each, made by make_territories
VOIVODESHIPS = (
	"Dolnośląskie",
	"Kujawsko-pomorskie",
	"Lubelskie",
	"Lubuskie",
	"Łódzkie",
	"Małopolskie",
	"Mazowieckie",
	"Opolskie",
	"Podkarpackie",
	"Podlaskie",
	"Pomorskie",
	"Śląskie",
	"Świętokrzyskie",
	"Warmińsko-mazurskie",
	"Wielkopolskie",
	"Zachodniopomorskie",
)


def can_ask() -> bool:
	return integrations_live() and (not frappe.in_test or bool(frappe.flags.live_test))


def look_up(nip: str) -> dict | None:
	"""
	The company of a NIP, as woocommerce_conduit's company_registry takes it; None when the site may not ask
	"""
	if not can_ask():
		return None
	settings = frappe.get_cached_doc(SETTINGS)
	if key := settings.get_password("gus_api_key", raise_exception=False):
		result = ask_gus(nip, key)
		if result["status"] != UNAVAILABLE:
			return result
	return ask_white_list(nip)


def call_gus(client: httpx.Client, action: str, body: str, sid: str = "") -> str:
	"""
	One SOAP request to BIR1, and the text of its `<{action}Result>`, which GUS sends inside a multipart answer
	"""
	envelope = (
		f'<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" xmlns:ns="{GUS_NAMESPACE}"'
		f' xmlns:dat="{GUS_NAMESPACE}/DataContract">'
		'<soap:Header xmlns:wsa="http://www.w3.org/2005/08/addressing">'
		f"<wsa:To>{GUS_URL}</wsa:To>"
		f"<wsa:Action>{GUS_NAMESPACE}/IUslugaBIRzewnPubl/{action}</wsa:Action></soap:Header>"
		f"<soap:Body><ns:{action}>{body}</ns:{action}></soap:Body></soap:Envelope>"
	)
	headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
	if sid:
		headers["sid"] = sid
	response = client.post(GUS_URL, content=envelope.encode(), headers=headers)
	response.raise_for_status()
	match = re.search(rf"<{action}Result>(.*?)</{action}Result>", response.text, re.DOTALL)
	return html.unescape(match.group(1)) if match else ""


def ask_gus(nip: str, key: str) -> dict:
	unavailable = {"status": UNAVAILABLE, "source": "GUS"}
	try:
		with httpx.Client(timeout=TIMEOUT) as client:
			# Empty when GUS refuses the key
			sid = call_gus(
				client, "Zaloguj", f"<ns:pKluczUzytkownika>{html.escape(key)}</ns:pKluczUzytkownika>"
			)
			if not sid:
				frappe.log_error("Polish Payments: GUS refused its key")
				return unavailable
			found = call_gus(
				client,
				"DaneSzukajPodmioty",
				f"<ns:pParametryWyszukiwania><dat:Nip>{nip}</dat:Nip></ns:pParametryWyszukiwania>",
				sid,
			)
		entries = [
			{field.tag: cstr(field.text).strip() for field in entry}
			for entry in ElementTree.fromstring(found).findall("dane")
		]
	except (httpx.HTTPError, ElementTree.ParseError):
		return unavailable
	if not entries:
		return unavailable
	if error := entries[0].get("ErrorCode"):
		return {"status": NOT_FOUND, "source": "GUS"} if error == GUS_NOT_FOUND else unavailable

	# A sole trader has an entry per register of theirs: one still trading goes first
	entry = sorted(entries, key=lambda row: bool(row.get("DataZakonczeniaDzialalnosci")))[0]
	number = "/".join(part for part in (entry.get("NrNieruchomosci"), entry.get("NrLokalu")) if part)
	# A village without streets is addressed by its name
	street = entry.get("Ulica") or entry.get("Miejscowosc")
	voivodeship = cstr(entry.get("Wojewodztwo")).capitalize()
	return {
		"status": FOUND,
		"source": "GUS",
		"name": entry.get("Nazwa"),
		"address_line1": " ".join(part for part in (street, number) if part),
		"pincode": entry.get("KodPocztowy"),
		"city": entry.get("Miejscowosc"),
		"territory": voivodeship if voivodeship in VOIVODESHIPS else "",
		# The day it closed, which is the entry's own only when none of theirs still trades
		"ended": entry.get("DataZakonczeniaDzialalnosci") or None,
	}


def ask_white_list(nip: str) -> dict:
	"""
	The VAT payers, and those removed in the last five years: a company never registered for VAT isn't there
	"""
	source = "Ministry of Finance"
	try:
		response = httpx.get(WHITE_LIST_URL.format(nip=nip), params={"date": nowdate()}, timeout=TIMEOUT)
		response.raise_for_status()
		subject = response.json()["result"]["subject"]
	except (httpx.HTTPError, ValueError, KeyError, TypeError):
		return {"status": UNAVAILABLE, "source": source}
	if not subject:
		return {"status": NOT_FOUND, "source": source}
	address = cstr(subject.get("workingAddress") or subject.get("residenceAddress")).strip()
	match = re.match(r"^(.*?),?\s*(\d{2}-\d{3})\s+(.+)$", address)
	line1, pincode, city = match.groups() if match else (address, "", "")
	return {
		"status": FOUND,
		"source": source,
		"name": subject.get("name"),
		"address_line1": line1,
		"pincode": pincode,
		"city": city,
		"territory": "",
	}


def make_territories() -> None:
	"""
	A Territory for each voivodeship, under the root one (none before the setup wizard)
	"""
	root = frappe.db.get_value("Territory", {"is_group": 1, "parent_territory": ["is", "not set"]})
	if not root:
		return
	for name in VOIVODESHIPS:
		if not frappe.db.exists("Territory", name):
			frappe.get_doc({"doctype": "Territory", "territory_name": name, "parent_territory": root}).insert(
				ignore_permissions=True
			)
