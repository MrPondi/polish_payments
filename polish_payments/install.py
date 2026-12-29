import click
import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from woocommerce_conduit.tasks.taxes import get_vat_rows

from polish_payments.company_registry import make_territories
from polish_payments.custom_fields import make_custom_fields
from polish_payments.payment_methods import SETTINGS, make_clearing_accounts, make_modes_of_payment
from polish_payments.processors import PROCESSORS
from polish_payments.proforma_print import PRINT_FORMAT

# The defaults every new Sales Invoice takes: the advances of its Sales Orders, and only the part of each that
# is allocated to them, so the surplus of a payment above its order stays for a refund rather than paying
# another order of the Customer's
INVOICE_DEFAULTS = {"allocate_advances_automatically": "1", "only_include_allocated_payments": "1"}
# How Polish documents write an amount, 6 699,00 zł: a space between thousands and a comma before the grosze,
# where Frappe's number format for Poland has 6.699,00, with the symbol first
POLISH_NUMBER_FORMAT = "# ###,##"
FRAPPES_POLISH_NUMBER_FORMAT = "#.###,##"


def before_install():
	"""
	The Modes of Payment, before Frappe saves each settings doctype with its defaults (`init_singles`), which
	link to them: a fresh site has none, and the save would fail on the link
	"""
	make_modes_of_payment()


def after_install():
	set_up()


def after_migrate():
	# A company or a shop added since gets its clearing accounts, and a settings field added since its default
	set_up()
	warn_if_off()


def warn_if_off() -> None:
	"""
	A warning in the migrate's output while a processor is enabled and the site may not call it. The switch is
	never set here.
	"""
	from polish_payments.live import CONFIG_KEY, integrations_live
	from polish_payments.processors import get_enabled_processors

	enabled = [processor.name for processor in get_enabled_processors().values()]
	if not enabled or integrations_live():
		return
	click.secho(
		f"polish_payments: {CONFIG_KEY} isn't on in {frappe.local.site}'s site_config.json, so {', '.join(enabled)}"
		f" is never asked whether its orders were paid. The site that runs the shop sets it with `bench --site"
		f" {frappe.local.site} set-config -p {CONFIG_KEY} 1`; a restored or copied site never should.",
		fg="yellow",
	)


def set_up() -> None:
	"""
	What the app needs, made when missing and never changed once a person has set it: its custom fields (set
	again as custom_fields.py says), the Modes of Payment,
	the settings' defaults (which preset each settings page's Mode of Payment to the one made), the processors'
	clearing accounts, and ERPNext's Proforma Invoice. Then what the shop's invoices need, set again on every
	migrate, as the app depends on it: totals in grosze, VAT included in the shop's prices, and invoices that
	take their orders' advances. And amounts written as Polish documents write them, unless a person chose
	another format.
	"""
	make_custom_fields()
	make_modes_of_payment()
	for doctype in (SETTINGS, *(processor.settings_doctype for processor in PROCESSORS)):
		set_settings_defaults(doctype)
	make_clearing_accounts()
	enable_proformas()
	set_proforma_print_format()
	disable_rounded_total()
	include_vat_in_shop_prices()
	set_invoice_defaults()
	format_polish_amounts()
	make_territories()


def set_settings_defaults(doctype: str) -> None:
	"""
	Store the default of each field of a Single that has nothing stored. Frappe gives a Single its defaults
	only while nothing of it is stored (`Document.load_from_db`), while `get_single_value` reads what is
	stored, so a setting never saved would read empty. That also gives a field added later its default,
	without a patch.

	A field a person emptied keeps its empty value: the Single's save stores every field, empty ones
	included, so it isn't filled in again.
	"""
	stored = frappe.db.get_singles_dict(doctype)
	defaults = {
		df.fieldname: df.default
		for df in frappe.get_meta(doctype).fields
		if df.default and not df.is_virtual and df.fieldname not in stored
	}
	if defaults:
		frappe.db.set_single_value(doctype, defaults, update_modified=False)


def enable_proformas() -> None:
	"""
	ERPNext's Proforma Invoice throws unless Selling Settings enable it
	"""
	if not frappe.db.get_single_value("Selling Settings", "enable_proforma_invoice"):
		frappe.db.set_single_value("Selling Settings", "enable_proforma_invoice", 1)


def set_proforma_print_format() -> None:
	"""
	The Polish "Faktura proforma" as the default proforma print format, unless a person picked another
	"""
	if frappe.db.exists("Print Format", PRINT_FORMAT) and not frappe.db.get_single_value(
		"Selling Settings", "default_proforma_print_format"
	):
		frappe.db.set_single_value("Selling Settings", "default_proforma_print_format", PRINT_FORMAT)


def disable_rounded_total() -> None:
	"""
	Global Defaults' Disable Rounded Total, so a document keeps its grosze and a payment of the shop's total
	pays it. Saved as a document, as its `on_update` makes it the default of the selling and buying doctypes.
	Before the setup wizard Global Defaults can't be saved (it has no default currency yet), so it is only
	stored, and the wizard's own save of Global Defaults applies it.
	"""
	global_defaults = frappe.get_single("Global Defaults")
	if global_defaults.disable_rounded_total:
		return
	if global_defaults.default_currency:
		global_defaults.disable_rounded_total = 1
		global_defaults.save(ignore_permissions=True)
	else:
		frappe.db.set_single_value("Global Defaults", "disable_rounded_total", 1)


def include_vat_in_shop_prices() -> None:
	"""
	The shops' prices are gross: "Is this Tax included in Basic Rate?" on the VAT rows of each WooCommerce
	Server's Sales Taxes and Charges Template, the rows conduit taxes the lines with and reads as
	`prices_include_tax`. A template ERPNext won't save is logged and left as it is, so a migrate doesn't fail
	on it.
	"""
	servers = frappe.get_all(
		"WooCommerce Server",
		filters={"sales_taxes_and_charges_template": ["is", "set"]},
		fields=["name", "sales_taxes_and_charges_template"],
	)
	for server in servers:
		rows = {row.name for row in get_vat_rows(server) if not row.included_in_print_rate}
		if not rows:
			continue
		template = frappe.get_doc("Sales Taxes and Charges Template", server.sales_taxes_and_charges_template)
		for row in template.taxes:
			if row.name in rows:
				row.included_in_print_rate = 1
		try:
			template.save(ignore_permissions=True)
		except frappe.ValidationError:
			frappe.log_error(
				f"Polish Payments: VAT not included in the prices of {template.name}",
				reference_doctype=template.doctype,
				reference_name=template.name,
			)


def set_invoice_defaults() -> None:
	"""
	Every new Sales Invoice takes the advances of its Sales Orders (`INVOICE_DEFAULTS`), so one made from a paid
	order, by the app or a person, takes its Payment Entries: ERPNext's mapper takes advances only when
	`allocate_advances_automatically` is ticked, which it isn't by default
	"""
	for fieldname, value in INVOICE_DEFAULTS.items():
		current = frappe.db.get_value(
			"Property Setter",
			{"doc_type": "Sales Invoice", "field_name": fieldname, "property": "default"},
			"value",
		)
		if current != value:
			make_property_setter(
				"Sales Invoice", fieldname, "default", value, "Text", validate_fields_for_doctype=False
			)


def format_polish_amounts() -> None:
	"""
	Amounts as Polish documents write them, 6 699,00 zł, in place of Frappe's format for Poland (6.699,00, the
	symbol first), which the setup wizard sets: System Settings' number format, which the documents printed on
	the server use, and the currency PLN's, which the desk uses. Only where Frappe's is still set, so a person's
	choice stays.
	"""
	from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache

	if (
		frappe.db.get_single_value("System Settings", "country") == "Poland"
		and frappe.db.get_single_value("System Settings", "number_format") == FRAPPES_POLISH_NUMBER_FORMAT
	):
		frappe.db.set_single_value("System Settings", "number_format", POLISH_NUMBER_FORMAT)
		# What System Settings' on_update does: the default is what formats every number
		frappe.db.set_default("number_format", POLISH_NUMBER_FORMAT)
		clear_system_settings_cache()
	pln = frappe.db.get_value("Currency", "PLN", ["number_format", "symbol_on_right"], as_dict=True)
	if pln and pln.number_format in (None, "", FRAPPES_POLISH_NUMBER_FORMAT) and not pln.symbol_on_right:
		frappe.db.set_value("Currency", "PLN", {"number_format": POLISH_NUMBER_FORMAT, "symbol_on_right": 1})
