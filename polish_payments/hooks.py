app_name = "polish_payments"
app_title = "Polish Payments"
app_publisher = "Karol Parzonka"
app_description = "Finds out which Sales Orders have been paid, from the Polish payment processors and bank statements, and books their Payment Entries"
app_email = "me@pondi.dev"
app_license = "gpl-3.0"

# The Sales Orders are woocommerce_conduit's, and so is how the shop is read
required_apps = ["erpnext", "woocommerce_conduit"]

app_logo_url = "/assets/polish_payments/images/polish-payments-logo.svg"
app_home = "/desk/polish-payments"
add_to_apps_screen = [
	{
		"name": app_name,
		"logo": app_logo_url,
		"title": app_title,
		"route": app_home,
	}
]

# What the app and the shop's invoices need of the site (install.set_up). The Modes of Payment first: Frappe
# saves the settings, whose defaults link to them, before after_install
before_install = "polish_payments.install.before_install"
after_install = "polish_payments.install.after_install"
after_migrate = "polish_payments.install.after_migrate"

export_python_type_annotations = True

jinja = {
	# What the "Faktura proforma" print format shows beyond the Sales Order's own fields
	"methods": ["polish_payments.proforma_print.get_proforma_details"],
}

# Who a Polish NIP belongs to, which conduit asks when a Customer becomes a company or a company orders
woocommerce_company_registry = ["polish_payments.company_registry.look_up"]

doc_events = {
	"Sales Order": {
		# A bank transfer order's proforma, made by a job after commit
		"on_submit": "polish_payments.tasks.proformas.enqueue_proforma",
		# Its proforma made again when its lines change (Update Items)
		"on_update_after_submit": "polish_payments.tasks.proformas.enqueue_proforma_update",
		# Its proforma made again when its Customer became a company, whose name and NIP conduit gave it
		"woocommerce_buyer_changed": "polish_payments.tasks.proformas.enqueue_proforma_for_new_buyer",
		# Its invoice once paid in full, made by a job after commit: ERPNext writes `advance_paid`, and conduit
		# the status when it lifts a hold (a person released the shop's order from on-hold), with db_set, which
		# runs on_change
		"on_change": "polish_payments.tasks.invoices.enqueue_invoice",
		# A paid order's proforma isn't cancelled with it: the cancel is refused, saying why
		"before_cancel": "polish_payments.sales_order.before_cancel",
		# What waits on it closed when it is cancelled, and its unpaid proformas cancelled with it
		"on_cancel": "polish_payments.sales_order.on_cancel",
	},
	"Sales Invoice": {
		# Every invoice is dated when it is submitted
		"before_validate": "polish_payments.sales_invoice.date_when_submitted",
		# Its fiscal status: Pending while a consumer's waits for its receipt, Not Required once submitted without
		"validate": "polish_payments.sales_invoice.set_fiscal_status",
		# While the switch is on, a consumer's invoice is submitted only with its fiscal receipt
		"before_submit": "polish_payments.sales_invoice.refuse_consumer_invoice_without_receipt",
	},
}

scheduler_events = {
	# The processors are asked about the unpaid orders every hour, as conduit pulls them in
	"hourly_long": [
		"polish_payments.tasks.check_payments.check_payments",
	],
	# What got stuck after a payment: invoiced again, settled once booked by hand, or flagged for a person
	"daily_long": [
		"polish_payments.tasks.sweep.sweep",
	],
}
