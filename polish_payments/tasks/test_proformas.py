import json
from unittest.mock import patch

import frappe
from erpnext.controllers.accounts_controller import update_child_qty_rate
from erpnext.selling.doctype.proforma_invoice.proforma_invoice import ProformaInvoice
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_to_date, now_datetime, today

from polish_payments.booking import book_advance_payment
from polish_payments.install import set_up
from polish_payments.payment_methods import (
	BANK_TRANSFER,
	GATEWAY_ID_FIELD,
	PRZELEWY24,
	SETTINGS,
	get_bank_group,
	has_stored_gateways,
)
from polish_payments.proforma_print import PRINT_FORMAT, fmt, format_iban, get_proforma_details
from polish_payments.tasks import check_payments, proformas
from polish_payments.tests.fixtures import (
	COMPANY,
	CONTACT_EMAIL,
	SERVER,
	make_fiscal_year,
	make_import_log,
	make_sales_order,
	make_server,
	set_integrations_live,
)

ORDER_DATE = add_days(today(), -1)
IBAN = "PL61109010140000071219812874"


class ProformaCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		make_server()
		make_fiscal_year(ORDER_DATE)
		set_up()

	def setUp(self):
		frappe.db.savepoint("proformas_test")
		self.addCleanup(frappe.db.rollback, save_point="proformas_test")
		settings = frappe.get_doc(SETTINGS)
		settings.payment_method_map = []
		settings.append(
			"payment_method_map",
			{"woocommerce_server": SERVER, "payment_method": "bacs", "mode_of_payment": BANK_TRANSFER},
		)
		settings.append(
			"payment_method_map",
			{"woocommerce_server": SERVER, "payment_method": "przelewy24", "mode_of_payment": PRZELEWY24},
		)
		settings.make_proformas = 1
		settings.email_customers = 0
		settings.save()

		# The shop's orders by id, read through conduit, from a site that may read the shop
		set_integrations_live(self)
		self.wc_orders = {}
		self.patch(
			check_payments,
			"load_orders",
			side_effect=lambda server, ids, meta_keys: {
				str(i): self.wc_orders[str(i)] for i in ids if str(i) in self.wc_orders
			},
		)
		# No PDF is rendered (wkhtmltopdf reaches for the site's host) and no file is written, nothing is
		# emailed or enqueued, and no Error Log outlives the rollback
		self.patch(ProformaInvoice, "generate_and_attach_pdf")
		self.send = self.patch(proformas, "send_proforma_email")
		self.enqueue = self.patch(proformas.frappe, "enqueue")
		self.patch(frappe, "log_error")
		self.email_queue = frappe.db.count("Email Queue")
		self.addCleanup(lambda: self.assertEqual(frappe.db.count("Email Queue"), self.email_queue))

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def add_order(self, woocommerce_id=7101, payment_method="bacs", **values):
		sales_order = make_sales_order(woocommerce_id=woocommerce_id, transaction_date=ORDER_DATE, **values)
		self.wc_orders[str(woocommerce_id)] = _dict(payment_method=payment_method)
		return sales_order

	def get_proformas(self, sales_order):
		return frappe.get_all(
			"Proforma Invoice", filters={"sales_order": sales_order, "docstatus": 1}, pluck="name"
		)


class TestEnqueueProforma(ProformaCase):
	def test_enqueues_after_commit(self):
		sales_order = self.add_order()
		proformas.enqueue_proforma(sales_order)
		self.enqueue.assert_called_once()
		kwargs = self.enqueue.call_args.kwargs
		self.assertEqual(kwargs["sales_order"], sales_order.name)
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertTrue(kwargs["deduplicate"])
		self.assertEqual(kwargs["job_id"], f"polish_payments_proforma::{sales_order.name}")

	def test_not_for_an_order_of_no_shop(self):
		proformas.enqueue_proforma(make_sales_order(woocommerce_id=None, transaction_date=ORDER_DATE))
		self.enqueue.assert_not_called()

	def test_not_while_proformas_are_off(self):
		frappe.db.set_single_value(SETTINGS, "make_proformas", 0)
		proformas.enqueue_proforma(self.add_order())
		self.enqueue.assert_not_called()

	def test_not_in_an_order_import(self):
		sales_order = self.add_order()
		frappe.flags.woocommerce_order_import = True
		try:
			proformas.enqueue_proforma(sales_order)
		finally:
			frappe.flags.woocommerce_order_import = False
		self.enqueue.assert_not_called()

	def test_not_when_no_gateway_of_the_shop_is_a_bank_transfer(self):
		settings = frappe.get_doc(SETTINGS)
		settings.payment_method_map = [
			row for row in settings.payment_method_map if row.payment_method != "bacs"
		]
		settings.save()
		proformas.enqueue_proforma(self.add_order())
		self.enqueue.assert_not_called()


class TestStoredGateway(ProformaCase):
	"""
	The gateway id conduit keeps on the Sales Order, which spares reading the shop
	"""

	def setUp(self):
		super().setUp()
		if not has_stored_gateways():
			self.skipTest("this conduit keeps no gateway id on the Sales Order")

	def add_stored_order(self, gateway, woocommerce_id=7101):
		sales_order = make_sales_order(woocommerce_id=woocommerce_id, transaction_date=ORDER_DATE)
		sales_order.db_set(GATEWAY_ID_FIELD, gateway)
		return sales_order

	def test_a_bank_transfer_gets_its_proforma_without_reading_the_shop(self):
		sales_order = self.add_stored_order("bacs")
		proformas.enqueue_proforma(sales_order)
		self.enqueue.assert_called_once()
		# The shop doesn't list it, and isn't asked
		self.assertTrue(proformas.make_proforma(sales_order.name))
		check_payments.load_orders.assert_not_called()

	def test_another_gateway_is_not_enqueued(self):
		sales_order = self.add_stored_order("przelewy24")
		proformas.enqueue_proforma(sales_order)
		self.enqueue.assert_not_called()
		self.assertIsNone(proformas.make_proforma(sales_order.name))
		check_payments.load_orders.assert_not_called()


class TestMakeProforma(ProformaCase):
	def test_makes_a_submitted_proforma_of_all_lines(self):
		sales_order = self.add_order()
		name = proformas.make_proforma(sales_order.name)
		self.assertEqual(self.get_proformas(sales_order.name), [name])
		proforma = frappe.get_doc("Proforma Invoice", name)
		self.assertEqual(proforma.status, "Issued")
		self.assertEqual(proforma.print_format, PRINT_FORMAT)
		self.assertEqual(
			[item.so_detail for item in proforma.items], [item.name for item in sales_order.items]
		)
		self.assertEqual(proforma.total_qty, sales_order.total_qty)
		# Emailing customers is off
		self.send.assert_not_called()

	def test_once_per_sales_order(self):
		sales_order = self.add_order()
		proformas.make_proforma(sales_order.name)
		self.assertIsNone(proformas.make_proforma(sales_order.name))
		self.assertEqual(len(self.get_proformas(sales_order.name)), 1)

	def test_not_for_another_gateway(self):
		sales_order = self.add_order(payment_method="przelewy24")
		self.assertIsNone(proformas.make_proforma(sales_order.name))
		self.assertFalse(self.get_proformas(sales_order.name))

	def test_not_for_an_order_the_shop_no_longer_lists(self):
		sales_order = self.add_order()
		del self.wc_orders[sales_order.woocommerce_id]
		self.assertIsNone(proformas.make_proforma(sales_order.name))

	def test_a_job_whose_sales_order_is_gone_or_cancelled_does_nothing(self):
		# Queued after commit, it may run after its Sales Order was cancelled or deleted, or after the attempt
		# that queued it was rolled back
		cancelled = self.add_order(woocommerce_id=7104)
		cancelled.cancel()
		for name in ("SAL-ORD-NOT-THERE", cancelled.name):
			with self.subTest(name=name):
				self.assertIsNone(proformas.make_proforma(name))
				self.assertIsNone(proformas.remake_proforma(name))
		self.assertFalse(self.get_proformas(cancelled.name))
		frappe.log_error.assert_not_called()

	def test_the_shop_is_not_read_while_integrations_are_off(self):
		set_integrations_live(self, False)
		sales_order = self.add_order()
		self.assertIsNone(proformas.make_proforma(sales_order.name))
		check_payments.load_orders.assert_not_called()
		self.assertFalse(self.get_proformas(sales_order.name))

	def test_not_for_a_paid_or_closed_order(self):
		paid = self.add_order(woocommerce_id=7102)
		frappe.db.set_value("Sales Order", paid.name, "advance_paid", paid.grand_total)
		closed = self.add_order(woocommerce_id=7103)
		frappe.db.set_value("Sales Order", closed.name, "status", "Closed")
		for sales_order in (paid, closed):
			self.assertIsNone(proformas.make_proforma(sales_order.name))
			self.assertFalse(self.get_proformas(sales_order.name))

	def test_not_for_an_order_an_order_import_made(self):
		sales_order = self.add_order()
		make_import_log(sales_order)
		self.assertIsNone(proformas.make_proforma(sales_order.name))
		self.assertFalse(self.get_proformas(sales_order.name))


class TestCancelSalesOrder(ProformaCase):
	"""
	A Sales Order cancelled (conduit's, when the shop's order is cancelled, or a person's): its unpaid proformas
	go with it, as a submitted one would stop the cancel; a paid one's stay, and the cancel is refused saying so
	"""

	def get_comments(self, sales_order) -> list[str]:
		return frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Sales Order",
				"reference_name": sales_order,
				"comment_type": "Info",
			},
			pluck="content",
		)

	def pay(self, sales_order, amount=100):
		return book_advance_payment(
			frappe.get_doc("Sales Order", sales_order.name),
			mode_of_payment=PRZELEWY24,
			amount=amount,
			paid_on=ORDER_DATE,
			reference_no=f"CANCEL-TEST-{sales_order.name}",
		)

	def test_an_unpaid_orders_proformas_are_cancelled_with_it(self):
		sales_order = self.add_order()
		made = proformas.make_proforma(sales_order.name)
		# One a person made from the Sales Order's button too
		by_hand = proformas.create_proforma(sales_order).name
		# A real cancel: the hook runs before Frappe looks for the documents that link to the order
		frappe.get_doc("Sales Order", sales_order.name).cancel()
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "docstatus"), 2)
		for name in (made, by_hand):
			self.assertEqual(
				frappe.db.get_value("Proforma Invoice", name, ["docstatus", "status"]), (2, "Cancelled")
			)
		self.assertTrue(
			any(made in comment and by_hand in comment for comment in self.get_comments(sales_order.name))
		)

	def test_without_the_app_the_proforma_would_stop_the_cancel(self):
		# What the hook mends: Frappe refuses to cancel an order its submitted proforma links to
		sales_order = self.add_order()
		proformas.make_proforma(sales_order.name)
		with (
			patch("polish_payments.sales_order.cancel_unpaid_proformas"),
			self.assertRaises(frappe.LinkExistsError),
		):
			frappe.get_doc("Sales Order", sales_order.name).cancel()

	def test_an_order_without_a_proforma_is_cancelled_as_before(self):
		sales_order = self.add_order()
		frappe.get_doc("Sales Order", sales_order.name).cancel()
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "docstatus"), 2)
		self.assertFalse(self.get_comments(sales_order.name))

	def test_a_paid_orders_proforma_stays_and_the_cancel_is_refused(self):
		sales_order = self.add_order()
		proforma = proformas.make_proforma(sales_order.name)
		payment = self.pay(sales_order)
		for unlink in (0, 1):
			# Also when ERPNext unlinks the order's advances on its cancel, which would hide the payment
			with self.subTest(unlink=unlink):
				frappe.db.set_single_value(
					"Accounts Settings", "unlink_advance_payment_on_cancelation_of_order", unlink
				)
				with self.assertRaises(frappe.ValidationError) as raised:
					frappe.get_doc("Sales Order", sales_order.name).cancel()
				self.assertIn(proforma, str(raised.exception))
				self.assertIn(payment.name, str(raised.exception))
				self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "docstatus"), 1)
				self.assertEqual(frappe.db.get_value("Proforma Invoice", proforma, "docstatus"), 1)

	def test_an_order_paid_by_another_advance_keeps_its_proforma(self):
		# A Journal Entry's advance, which only advance_paid shows
		sales_order = self.add_order()
		proforma = proformas.make_proforma(sales_order.name)
		frappe.db.set_value("Sales Order", sales_order.name, "advance_paid", 100)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Sales Order", sales_order.name).cancel()
		self.assertEqual(frappe.db.get_value("Proforma Invoice", proforma, "docstatus"), 1)

	def test_a_paid_order_cancelled_once_its_proforma_was_cancelled_by_hand(self):
		sales_order = self.add_order()
		proforma = proformas.make_proforma(sales_order.name)
		payment = self.pay(sales_order)
		frappe.db.set_single_value("Accounts Settings", "unlink_advance_payment_on_cancelation_of_order", 1)
		frappe.get_doc("Proforma Invoice", proforma).cancel()
		frappe.get_doc("Sales Order", sales_order.name).cancel()
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "docstatus"), 2)
		# The payment is left to the person, unlinked by ERPNext
		self.assertEqual(frappe.db.get_value("Payment Entry", payment.name, "docstatus"), 1)


class TestSendProforma(ProformaCase):
	def setUp(self):
		super().setUp()
		frappe.db.set_single_value(SETTINGS, "email_customers", 1)
		self.patch(frappe, "are_emails_muted", return_value=False)

	def add_email_account(self):
		# Written as a row: its form would log in to the mail server
		frappe.get_doc(
			{
				"doctype": "Email Account",
				"email_account_name": "_Test Polish Payments Outgoing",
				"email_id": "shop@example.com",
				"enable_outgoing": 1,
				"default_outgoing": 1,
			}
		).db_insert()

	def test_sent_when_allowed(self):
		self.add_email_account()
		sales_order = self.add_order()
		name = proformas.make_proforma(sales_order.name)
		self.send.assert_called_once_with(name, CONTACT_EMAIL)

	def test_not_sent_without_an_email_account(self):
		proformas.make_proforma(self.add_order().name)
		self.send.assert_not_called()

	def test_not_sent_while_emails_are_muted(self):
		self.add_email_account()
		frappe.are_emails_muted.return_value = True
		proformas.make_proforma(self.add_order().name)
		self.send.assert_not_called()

	def test_not_sent_while_emailing_customers_is_off(self):
		self.add_email_account()
		frappe.db.set_single_value(SETTINGS, "email_customers", 0)
		proformas.make_proforma(self.add_order().name)
		self.send.assert_not_called()

	def test_a_failed_send_keeps_the_proforma(self):
		self.add_email_account()
		self.send.side_effect = frappe.ValidationError("No PDF")
		sales_order = self.add_order()
		name = proformas.make_proforma(sales_order.name)
		self.assertEqual(self.get_proformas(sales_order.name), [name])
		frappe.log_error.assert_called_once()

	def test_a_failed_send_queues_nothing_for_the_commit(self):
		self.add_email_account()
		sales_order = self.add_order()
		name = proformas.make_proforma(sales_order.name)
		queued = len(frappe.db.after_commit)

		def queue_then_fail(proforma, recipient):
			frappe.db.after_commit.add(lambda: None)
			raise frappe.ValidationError("No PDF")

		self.send.side_effect = queue_then_fail
		self.assertFalse(proformas.send_proforma(name, CONTACT_EMAIL))
		self.assertEqual(len(frappe.db.after_commit), queued)


class TestUnpaidBankTransfers(ProformaCase):
	def make_proforma(self, woocommerce_id, days_ago):
		sales_order = self.add_order(woocommerce_id=woocommerce_id)
		name = proformas.make_proforma(sales_order.name)
		frappe.db.set_value("Proforma Invoice", name, "proforma_date", add_days(today(), -days_ago))
		return sales_order, name

	def test_counts_proformas_unpaid_a_week_on(self):
		unpaid, overdue = self.make_proforma(7111, days_ago=8)
		self.make_proforma(7112, days_ago=2)
		paid, _name = self.make_proforma(7113, days_ago=8)
		frappe.db.set_value("Sales Order", paid.name, "advance_paid", paid.grand_total)
		self.assertEqual(proformas.get_unpaid_proformas(), [overdue])
		card = proformas.get_unpaid_bank_transfers_card()
		self.assertEqual(card["value"], 1)
		self.assertEqual(card["route"], ["List", "Sales Order"])
		self.assertEqual(card["route_options"], {"name": ["in", [unpaid.name]]})

	def test_who_cannot_read_sales_orders_sees_the_unpaid_proformas(self):
		self.make_proforma(7111, days_ago=8)
		_unpaid, overdue = self.make_proforma(7114, days_ago=8)
		has_permission = frappe.has_permission

		def no_sales_orders(doctype, *args, **kwargs):
			return False if doctype == "Sales Order" else has_permission(doctype, *args, **kwargs)

		with patch("frappe.has_permission", side_effect=no_sales_orders):
			card = proformas.get_unpaid_bank_transfers_card()
		self.assertEqual(card["value"], 2)
		self.assertEqual(card["route"], ["List", "Proforma Invoice"])
		self.assertIn(overdue, card["route_options"]["name"][1])


class TestMissingProformas(ProformaCase):
	"""
	The daily sweep's retry of the proformas whose job failed or never ran
	"""

	def setUp(self):
		super().setUp()
		if not has_stored_gateways():
			self.skipTest("this conduit keeps no gateway id on the Sales Order")

	def add_stored_order(self, woocommerce_id, gateway="bacs", transaction_date=ORDER_DATE):
		sales_order = make_sales_order(woocommerce_id=woocommerce_id, transaction_date=transaction_date)
		sales_order.db_set(GATEWAY_ID_FIELD, gateway)
		return sales_order

	def test_only_unpaid_open_bank_transfers_without_a_proforma_are_queued_again(self):
		missing = self.add_stored_order(7201)
		self.add_stored_order(7202, gateway="przelewy24")
		held = self.add_stored_order(7203)
		held.update_status("On Hold")
		with_proforma = self.add_stored_order(7204)
		proformas.make_proforma(with_proforma.name)
		paid = self.add_stored_order(7205)
		frappe.db.set_value("Sales Order", paid.name, "advance_paid", paid.grand_total)
		make_import_log(self.add_stored_order(7206))
		# Made more than RETRY_PROFORMAS_FOR_DAYS ago, though dated within lookback_days: not mailed now
		old = self.add_stored_order(7207)
		frappe.db.set_value(
			"Sales Order",
			old.name,
			"creation",
			add_to_date(now_datetime(), days=-proformas.RETRY_PROFORMAS_FOR_DAYS - 1),
			update_modified=False,
		)
		# A proforma a person cancelled is theirs: none is made again
		cancelled = self.add_stored_order(7208)
		frappe.get_doc("Proforma Invoice", proformas.make_proforma(cancelled.name)).cancel()
		self.assertEqual(proformas.get_orders_without_proforma(), [missing.name])

		self.enqueue.reset_mock()
		proformas.enqueue_missing_proformas()
		self.enqueue.assert_called_once()
		args, kwargs = self.enqueue.call_args
		self.assertEqual(args, ("polish_payments.tasks.proformas.make_proforma",))
		self.assertEqual(kwargs["sales_order"], missing.name)
		self.assertEqual(kwargs["job_id"], f"polish_payments_proforma::{missing.name}")
		self.assertTrue(kwargs["deduplicate"])
		self.assertEqual(kwargs["queue"], "long")

		# The job it queues makes it, once
		self.assertTrue(proformas.make_proforma(missing.name))
		self.assertEqual(proformas.get_orders_without_proforma(), [])

	def test_none_while_proformas_are_off(self):
		self.add_stored_order(7201)
		frappe.db.set_single_value(SETTINGS, "make_proformas", 0)
		self.assertEqual(proformas.get_orders_without_proforma(), [])

	def test_one_still_without_a_day_on_is_on_the_card(self):
		sales_order = self.add_stored_order(7201)
		self.assertEqual(proformas.get_unpaid_bank_transfers_card()["value"], 0)
		frappe.db.set_value(
			"Sales Order", sales_order.name, "creation", add_days(today(), -2), update_modified=False
		)
		card = proformas.get_unpaid_bank_transfers_card()
		self.assertEqual(card["value"], 1)
		self.assertEqual(card["route_options"], {"name": ["in", [sales_order.name]]})


class TestPrintFormat(ProformaCase):
	def add_vat(self, sales_order_values):
		account = frappe.get_all(
			"Account",
			filters={"company": COMPANY, "account_type": "Tax", "is_group": 0},
			pluck="name",
			limit=1,
		)[0]
		sales_order_values["taxes"] = [
			{
				"charge_type": "On Net Total",
				"account_head": account,
				"description": "VAT 23% @ 23.0",
				"rate": 23,
				"included_in_print_rate": 1,
			}
		]

	def add_bank_account(self):
		frappe.get_doc({"doctype": "Bank", "bank_name": "_Test PP Bank", "swift_number": "TESTPLPW"}).insert()
		account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "_Test PP Bank",
				"company": COMPANY,
				"parent_account": get_bank_group(COMPANY),
				"account_type": "Bank",
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": "_Test PP Account",
				"bank": "_Test PP Bank",
				"company": COMPANY,
				"is_company_account": 1,
				"is_default": 1,
				"account": account.name,
				"iban": IBAN,
			}
		).insert()

	def render(self, sales_order):
		"""
		What ERPNext prints for a proforma: the Sales Order copy, as HTML (its PDF is rendered from it)
		"""
		proforma = frappe.get_doc("Proforma Invoice", proformas.make_proforma(sales_order.name))
		copy = proforma.get_sales_order_copy()
		return copy, frappe.get_print("Sales Order", sales_order.name, print_format=PRINT_FORMAT, doc=copy)

	def test_prints_the_vat_and_the_account(self):
		self.add_bank_account()
		values = {}
		self.add_vat(values)
		sales_order = self.add_order(rate=1234.5, **values)
		copy, html = self.render(sales_order)
		details = get_proforma_details(copy)
		self.assertEqual(details.number, copy.proforma_no)
		self.assertIn(copy.proforma_no, html)
		self.assertIn("W tytule przelewu prosimy podać", html)
		self.assertIn(format_iban(IBAN), html)
		self.assertIn("TESTPLPW", html)

		[line] = details.lines
		self.assertEqual(line.vat_rate, "23%")
		self.assertEqual(line.net_amount, fmt(1003.66, copy))
		self.assertEqual(line.vat_amount, fmt(230.84, copy))
		self.assertEqual(line.gross_amount, fmt(1234.5, copy))
		self.assertEqual([tax.label for tax in details.taxes], ["VAT 23%"])

	def test_prints_without_a_bank_account(self):
		sales_order = self.add_order()
		copy, html = self.render(sales_order)
		self.assertIsNone(get_proforma_details(copy).bank)
		self.assertIn(copy.proforma_no, html)


class TestFormatIban(IntegrationTestCase):
	def test_groups_of_four(self):
		self.assertEqual(format_iban(" pl61 1090101400000712 19812874"), "PL61 1090 1014 0000 0712 1981 2874")


class TestRemakeProforma(ProformaCase):
	def change_lines(self, sales_order, qty=2):
		"""
		Update Items, as conduit runs it when the shop's order changes
		"""
		row = sales_order.items[0]
		trans_items = [
			{
				"docname": row.name,
				"item_code": row.item_code,
				"qty": qty,
				"rate": row.rate,
				"delivery_date": row.delivery_date,
				"warehouse": row.warehouse,
				"uom": row.uom,
				"conversion_factor": row.conversion_factor,
			}
		]
		update_child_qty_rate("Sales Order", json.dumps(trans_items, default=str), sales_order.name)
		sales_order.reload()
		return sales_order

	def test_changed_lines_make_the_proforma_again(self):
		sales_order = self.add_order()
		old = proformas.make_proforma(sales_order.name)
		self.change_lines(sales_order)
		self.assertIn(
			"polish_payments.tasks.proformas.remake_proforma",
			[call.args[0] for call in self.enqueue.call_args_list],
		)
		new = proformas.remake_proforma(sales_order.name)
		self.assertEqual(self.get_proformas(sales_order.name), [new])
		self.assertEqual(frappe.db.get_value("Proforma Invoice", old, "docstatus"), 2)
		self.assertEqual(frappe.get_doc("Proforma Invoice", new).items[0].qty, 2)
		# Once made again, it matches
		self.assertIsNone(proformas.remake_proforma(sales_order.name))

	def test_unchanged_lines_keep_the_proforma(self):
		sales_order = self.add_order()
		proformas.make_proforma(sales_order.name)
		self.enqueue.reset_mock()
		proformas.enqueue_proforma_update(sales_order)
		self.enqueue.assert_not_called()

	def test_a_paid_order_keeps_its_proforma(self):
		sales_order = self.add_order()
		old = proformas.make_proforma(sales_order.name)
		self.change_lines(sales_order)
		frappe.db.set_value("Sales Order", sales_order.name, "advance_paid", 100)
		self.assertIsNone(proformas.remake_proforma(sales_order.name))
		self.assertEqual(self.get_proformas(sales_order.name), [old])

	def test_a_persons_proformas_are_left_to_them(self):
		sales_order = self.add_order()
		proformas.make_proforma(sales_order.name)
		proformas.create_proforma(sales_order)
		self.change_lines(sales_order)
		self.assertIsNone(proformas.remake_proforma(sales_order.name))
		self.assertEqual(len(self.get_proformas(sales_order.name)), 2)
