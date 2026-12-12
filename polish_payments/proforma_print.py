"""
What the Polish proforma print format ("Faktura proforma") shows beyond the Sales Order's own fields: the
seller with its NIP and address, the account to pay to, and each line's VAT. ERPNext renders a Proforma
Invoice as its Sales Order, with `proforma_no` and `proforma_date` set on an unsaved copy.
"""

import json
import re

import frappe
from frappe.contacts.doctype.address.address import get_company_address
from frappe.utils import cstr, flt, fmt_money

PRINT_FORMAT = "Faktura proforma"


def get_proforma_details(doc) -> frappe._dict:
	"""
	The proforma's number and date, the seller, the bank account and the lines with their VAT, for the print
	format (a jinja method)
	"""
	company = frappe.get_cached_doc("Company", doc.company)
	return frappe._dict(
		number=doc.get("proforma_no") or doc.name,
		date=doc.get("proforma_date") or doc.transaction_date,
		seller=frappe._dict(
			name=company.company_name,
			tax_id=company.tax_id,
			address=get_company_address(doc.company).get("company_address_display"),
		),
		bank=get_bank_details(doc.company),
		lines=get_lines(doc),
		taxes=get_tax_rows(doc),
	)


def get_bank_details(company: str) -> frappe._dict | None:
	"""
	The company's default Bank Account, which customers pay proformas to
	"""
	account = frappe.db.get_value(
		"Bank Account",
		{"company": company, "is_company_account": 1, "is_default": 1, "disabled": 0},
		["iban", "bank_account_no", "bank"],
		as_dict=True,
	)
	if not account or not (account.iban or account.bank_account_no):
		return None
	return frappe._dict(
		number=format_iban(account.iban) if account.iban else account.bank_account_no,
		bank=account.bank,
		swift=frappe.db.get_value("Bank", account.bank, "swift_number") if account.bank else None,
	)


def format_iban(iban: str) -> str:
	"""
	An IBAN as it is printed, in groups of four: PL58 1020 2313 …
	"""
	iban = "".join(cstr(iban).split()).upper()
	return " ".join(iban[i : i + 4] for i in range(0, len(iban), 4))


def get_lines(doc) -> list[frappe._dict]:
	"""
	Each line with its net amount, its VAT rate and amount, and its gross amount, as ERPNext worked them out
	(`item_wise_tax_details`). Charges such as shipping are rows of the taxes table, not lines.
	"""
	taxes = {}
	for item_row, rate, amount in get_item_taxes(doc):
		line = taxes.setdefault(item_row, {"rate": 0.0, "amount": 0.0})
		line["rate"] += flt(rate)
		line["amount"] += flt(amount)
	conversion_rate = flt(doc.get("conversion_rate")) or 1

	lines = []
	for item in doc.items:
		if item.name in taxes:
			rate = taxes[item.name]["rate"]
			vat = flt(taxes[item.name]["amount"] / conversion_rate, 2)
		else:
			rate = sum(flt(value) for value in parse_tax_rates(item.get("item_tax_rate")).values())
			vat = 0.0
		net = flt(item.net_amount, 2)
		gross = flt(net + vat, 2)
		lines.append(
			frappe._dict(
				idx=item.idx,
				item_name=item.item_name,
				qty=f"{flt(item.qty):g}".replace(".", ","),
				uom=item.uom,
				gross_rate=fmt(gross / flt(item.qty) if flt(item.qty) else 0, doc),
				vat_rate=f"{flt(rate, 2):g}%",
				net_amount=fmt(net, doc),
				vat_amount=fmt(vat, doc),
				gross_amount=fmt(gross, doc),
			)
		)
	return lines


def get_tax_rows(doc) -> list[frappe._dict]:
	"""
	The taxes and charges with an amount, labelled without the " @ 23.0" ERPNext adds to a tax's description
	"""
	return [
		frappe._dict(
			label=re.sub(r"\s*@\s*[\d.,]+\s*%?\s*$", "", cstr(tax.description)) or tax.account_head,
			amount=fmt(tax.tax_amount, doc),
		)
		for tax in doc.get("taxes") or []
		if flt(tax.tax_amount)
	]


def get_item_taxes(doc) -> list[tuple[str, float, float]]:
	"""
	Each line's tax rows (its row name, the rate and the amount in the company currency). A Sales Order
	recalculated in memory, as a proforma's copy is, has them only in `_item_wise_tax_details`: ERPNext empties
	the table until the document is saved.
	"""
	if doc.get("_item_wise_tax_details"):
		return [(row.item.name, row.rate, row.amount) for row in doc._item_wise_tax_details]
	return [(row.item_row, row.rate, row.amount) for row in doc.get("item_wise_tax_details") or []]


def parse_tax_rates(item_tax_rate) -> dict:
	try:
		rates = json.loads(item_tax_rate or "{}")
	except ValueError:
		return {}
	return rates if isinstance(rates, dict) else {}


def fmt(amount: float, doc) -> str:
	return fmt_money(amount, precision=2, currency=doc.currency)
