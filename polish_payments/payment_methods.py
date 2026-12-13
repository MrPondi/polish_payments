"""
How the orders of a shop are paid: the Payment Method Map of Polish Payments Settings, the Modes of Payment
the app makes, and the clearing accounts of the processors.

The map says gateway -> Mode of Payment, and the settings pages say which Mode of Payment is handled how:
Polish Payments Settings' bank transfer one, and each provider's own. The app handles exactly the Sales Orders
whose gateway maps to a Mode of Payment that is picked, and every Payment Entry it makes takes that Mode of
Payment.
"""

import frappe
from frappe import _
from frappe.utils import cstr

SETTINGS = "Polish Payments Settings"
# The Modes of Payment the app makes, plain like ERPNext's stock ones. The settings pages are preset to them.
BANK_TRANSFER = "Przelew bankowy"
PRZELEWY24 = "Przelewy24"
# conduit's field of the gateway id on the Sales Order, written on create and on every pull
GATEWAY_ID_FIELD = "woocommerce_payment_method_id"


def has_stored_gateways() -> bool:
	"""
	Whether conduit keeps the gateway id on the Sales Order: an older conduit doesn't
	"""
	return frappe.get_meta("Sales Order").has_field(GATEWAY_ID_FIELD)


def get_stored_gateway(sales_order) -> str | None:
	"""
	The gateway id conduit keeps on a Sales Order (a document or a row that has the field), or None when it
	keeps none: an older conduit, an order not pulled since, or one placed without a gateway. The shop is read
	for it then.
	"""
	if not has_stored_gateways():
		return None
	return cstr(sales_order.get(GATEWAY_ID_FIELD)).strip() or None


def get_payment_method_map() -> dict[tuple[str, str], str]:
	"""
	The Mode of Payment of each shop gateway that has one, by (WooCommerce Server, gateway id)
	"""
	rows = frappe.get_all(
		"Polish Payments Method",
		filters={"parenttype": SETTINGS, "parentfield": "payment_method_map"},
		fields=["woocommerce_server", "payment_method", "mode_of_payment"],
	)
	return {
		(row.woocommerce_server, cstr(row.payment_method).strip()): row.mode_of_payment
		for row in rows
		if row.mode_of_payment
	}


def get_mode_of_payment(woocommerce_server: str, payment_method: str | None) -> str | None:
	"""
	The Mode of Payment an order of this shop paid with this gateway maps to, if any
	"""
	return get_payment_method_map().get((woocommerce_server, cstr(payment_method).strip()))


def get_bank_transfer_mode_of_payment() -> str | None:
	return frappe.db.get_single_value(SETTINGS, "bank_transfer_mode_of_payment") or None


def get_mode_of_payment_account(mode_of_payment: str, company: str) -> str | None:
	"""
	The account a payment of this Mode of Payment is booked on for the company: for a processor, its clearing
	account
	"""
	return frappe.db.get_value(
		"Mode of Payment Account", {"parent": mode_of_payment, "company": company}, "default_account"
	)


def get_picked_modes_of_payment() -> dict[str, str]:
	"""
	The Modes of Payment the settings pages picked, each with the doctype that picked it. One Mode of Payment
	is picked once, so that each order is handled one way.
	"""
	from polish_payments.processors import PROCESSORS

	picked = {}
	if mode_of_payment := get_bank_transfer_mode_of_payment():
		picked[mode_of_payment] = SETTINGS
	for processor in PROCESSORS:
		if mode_of_payment := processor.get_mode_of_payment():
			picked.setdefault(mode_of_payment, processor.settings_doctype)
	return picked


def validate_mode_of_payment_not_picked(doctype: str, mode_of_payment: str | None) -> None:
	"""
	Refuse a Mode of Payment that another settings page has picked
	"""
	if not mode_of_payment:
		return
	other = get_picked_modes_of_payment().get(mode_of_payment)
	if other and other != doctype:
		frappe.throw(
			_(
				"Mode of Payment {0} is picked in {1} already. Each handling needs a Mode of Payment of its own."
			).format(frappe.bold(mode_of_payment), frappe.bold(_(other)))
		)


def make_modes_of_payment() -> None:
	"""
	The app's Modes of Payment, when missing: plain ones of type Bank, without custom fields
	"""
	from polish_payments.processors import PROCESSORS

	for name in [BANK_TRANSFER, *(processor.default_mode_of_payment for processor in PROCESSORS)]:
		if frappe.db.exists("Mode of Payment", name):
			continue
		frappe.get_doc(
			{"doctype": "Mode of Payment", "mode_of_payment": name, "type": "Bank", "enabled": 1}
		).insert(ignore_permissions=True)


def get_shop_companies() -> list[str]:
	"""
	The companies of the WooCommerce Servers
	"""
	return sorted(
		set(frappe.get_all("WooCommerce Server", filters={"company": ["is", "set"]}, pluck="company"))
	)


def make_clearing_accounts(companies: list[str] | None = None) -> None:
	"""
	For each company of a WooCommerce Server and each processor, its clearing account, when its Mode of Payment
	has no account for the company: an Account of type Bank named after the processor, in the company's
	Bank Accounts group, set as the Mode of Payment's account for the company. An account or row a person
	set is never changed.
	"""
	from polish_payments.processors import PROCESSORS

	for processor in PROCESSORS:
		mode_of_payment = processor.get_mode_of_payment()
		if not mode_of_payment or not frappe.db.exists("Mode of Payment", mode_of_payment):
			continue
		for company in companies if companies is not None else get_shop_companies():
			make_clearing_account(processor.account_name, mode_of_payment, company)


def make_clearing_account(account_name: str, mode_of_payment: str, company: str) -> str | None:
	"""
	The account of a Mode of Payment for a company, made as a processor's clearing account when it has none.
	An account of that name in the company is taken as it is. None when the company has no Bank Accounts
	group to put it in.
	"""
	if account := get_mode_of_payment_account(mode_of_payment, company):
		return account

	account = frappe.db.get_value(
		"Account", {"company": company, "account_name": account_name, "is_group": 0}, "name"
	)
	if not account:
		parent = get_bank_group(company)
		if not parent:
			return None
		account = (
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": account_name,
					"parent_account": parent,
					"company": company,
					"account_type": "Bank",
					"account_currency": frappe.get_cached_value("Company", company, "default_currency"),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	doc = frappe.get_doc("Mode of Payment", mode_of_payment)
	doc.append("accounts", {"company": company, "default_account": account})
	doc.save(ignore_permissions=True)
	return account


def get_bank_group(company: str) -> str | None:
	"""
	The company's Bank Accounts group: its first group account of type Bank
	"""
	groups = frappe.get_all(
		"Account",
		filters={"company": company, "account_type": "Bank", "is_group": 1},
		order_by="lft asc",
		pluck="name",
		limit=1,
	)
	return groups[0] if groups else None
