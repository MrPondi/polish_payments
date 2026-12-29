"""
What the tests book on, made inside the test's transaction, which IntegrationTestCase rolls back: a company of
its own with its chart of accounts, a shop of that company, a Customer, an Item and submitted Sales Orders.
Nothing is committed, so the dev site keeps none of it. It needs a site whose setup wizard is done (the root
groups, UOMs, Price Lists), as the dev site's is and CI's (woocommerce_conduit's `setup_site`).
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today
from woocommerce_conduit import integrations

from polish_payments.payment_methods import GATEWAY_ID_FIELD

COMPANY = "_Test Polish Payments"
ABBR = "_TPP"
SERVER = "polish-payments.example.com"
CUSTOMER = "_Test Polish Payments Customer"
ITEM = "_Test Polish Payments Item"
CONTACT_EMAIL = "buyer@example.com"


def make_company() -> str:
	if not frappe.db.exists("Company", COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": COMPANY,
				"abbr": ABBR,
				"default_currency": "PLN",
				"country": "Poland",
				"chart_of_accounts": "Standard",
			}
		).insert()
	return COMPANY


def make_fiscal_year(date) -> None:
	"""
	A Fiscal Year of the company that has the date, unless one has it
	"""
	from erpnext.accounts.utils import FiscalYearError, get_fiscal_year

	try:
		get_fiscal_year(date, company=COMPANY)
		return
	except FiscalYearError:
		pass
	year = getdate(date).year
	frappe.get_doc(
		{
			"doctype": "Fiscal Year",
			"year": f"{year} {ABBR}",
			"year_start_date": f"{year}-01-01",
			"year_end_date": f"{year}-12-31",
			"companies": [{"company": COMPANY}],
		}
	).insert()


def make_server() -> str:
	"""
	A shop of the company, written as a row: its form would ask the shop
	"""
	make_company()
	if not frappe.db.exists("WooCommerce Server", SERVER):
		frappe.get_doc(
			{
				"doctype": "WooCommerce Server",
				"name": SERVER,
				"woocommerce_server_url": f"https://{SERVER}",
				"company": COMPANY,
				"enabled": 1,
				"pause_order_sync": 1,
			}
		).db_insert()
	return SERVER


def make_customer() -> str:
	if not frappe.db.exists("Customer", CUSTOMER):
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": CUSTOMER,
				"customer_type": "Individual",
				"customer_group": get_leaf("Customer Group"),
				"territory": get_leaf("Territory"),
			}
		).insert()
	return CUSTOMER


def make_item() -> str:
	if not frappe.db.exists("Item", ITEM):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": ITEM,
				"item_name": ITEM,
				"item_group": get_leaf("Item Group"),
				"stock_uom": "Nos",
				"is_stock_item": 0,
			}
		).insert()
	return ITEM


def get_leaf(doctype: str) -> str:
	return frappe.get_all(doctype, filters={"is_group": 0}, order_by="lft", pluck="name", limit=1)[0]


def make_sales_order(
	rate: float = 1234.5,
	woocommerce_id: str | int | None = 7001,
	transaction_date=None,
	submit: bool = True,
	payment_method: str = "przelewy24",
	**values,
):
	"""
	A Sales Order of the shop's order `woocommerce_id`, placed with the gateway `payment_method` and without a
	NIP, submitted. Its WooCommerce fields are written after the submit, so no hook of conduit's takes it for a
	synced order.
	"""
	make_server()
	transaction_date = transaction_date or today()
	make_fiscal_year(transaction_date)
	sales_order = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"company": COMPANY,
			"customer": make_customer(),
			"transaction_date": transaction_date,
			"delivery_date": add_days(transaction_date, 7),
			"currency": "PLN",
			"conversion_rate": 1,
			"selling_price_list": frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}),
			"contact_email": CONTACT_EMAIL,
			# As the shop's site is set up (Global Defaults' Disable Rounded Total), whatever this site's says
			"disable_rounded_total": 1,
			"items": [{"item_code": make_item(), "qty": 1, "rate": rate}],
			**values,
		}
	).insert()
	if submit:
		sales_order.submit()
	if woocommerce_id is not None:
		woocommerce = {
			"woocommerce_server": SERVER,
			"woocommerce_id": str(woocommerce_id),
			GATEWAY_ID_FIELD: payment_method,
		}
		frappe.db.set_value("Sales Order", sales_order.name, woocommerce, update_modified=False)
		sales_order.update(woocommerce)
	return sales_order


def set_integrations_live(test, live: bool = True) -> None:
	"""
	The site's `integrations_live` for one test, whatever the site's config says: the hourly check and the
	sweep ask the processors (mocked) only while it is on, and the shared live workflow turns it on for every
	test
	"""
	patcher = patch.object(integrations, "get_switch_value", return_value=1 if live else None)
	patcher.start()
	test.addCleanup(patcher.stop)


def make_import_log(sales_order, result: str = "Needs Review") -> str:
	"""
	A WooCommerce Order Import of the shop that made the Sales Order, and its log's row of the order, written as
	rows: the import's job makes them
	"""
	order_import = frappe.get_doc(
		{
			"doctype": "WooCommerce Order Import",
			"name": frappe.generate_hash(length=10),
			"woocommerce_server": SERVER,
		}
	)
	order_import.db_insert()
	log = frappe.get_doc(
		{
			"doctype": "WooCommerce Order Import Log",
			"name": frappe.generate_hash(length=10),
			"order_import": order_import.name,
			"result": result,
			"woocommerce_id": sales_order.woocommerce_id,
			"sales_order": sales_order.name if result in ("Paid", "Needs Review") else None,
		}
	)
	log.db_insert()
	return log.name
