// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.provide("polish_payments");

frappe.ui.form.on("Przelewy24 Settings", {
	setup(frm) {
		frm.set_query("mode_of_payment", () => ({ filters: { enabled: 1 } }));
	},

	refresh(frm) {
		if (!frm.doc.enabled || frm.is_dirty() || !frappe.model.can_create("Payment Entry"))
			return;
		frm.add_custom_button(__("Check Payments"), () =>
			polish_payments.check_payments("Przelewy24")
		);
	},
});

// Asks the processor now, as the hourly check does: about every unpaid order in the background, or about one
// Sales Order at once, showing what it said
polish_payments.check_payments = function (processor) {
	const dialog = new frappe.ui.Dialog({
		title: __("Check {0} Payments", [processor]),
		fields: [
			{
				fieldname: "sales_order",
				fieldtype: "Link",
				options: "Sales Order",
				label: __("Sales Order"),
				description: __(
					"Leave empty to check every unpaid order of {0} in the background, as every hour.",
					[processor]
				),
				get_query: () => ({
					filters: { docstatus: 1, woocommerce_id: ["is", "set"] },
				}),
			},
		],
		primary_action_label: __("Check"),
		primary_action({ sales_order }) {
			dialog.hide();
			if (sales_order) {
				polish_payments.check_one_order(sales_order);
				return;
			}
			frappe.call({
				method: "polish_payments.tasks.check_payments.check_payments_now",
				args: { processor },
				callback: (r) => {
					frappe.show_alert({
						message: r.message
							? __("Checking the payments of {0} in the background", [processor])
							: __("The payments of {0} are being checked already", [processor]),
						indicator: "blue",
					});
				},
			});
		},
	});
	dialog.show();
};

polish_payments.check_one_order = function (sales_order) {
	frappe.call({
		method: "polish_payments.tasks.check_payments.check_payment",
		args: { sales_order },
		freeze: true,
		freeze_message: __("Asking the payment processor..."),
		callback: (r) => {
			const result = r.message;
			if (!result) return;
			const link = (doctype, name) => frappe.utils.get_form_link(doctype, name, true);
			const payment = result.payment_entry
				? "<br>" + __("Payment Entry: {0}", [link("Payment Entry", result.payment_entry)])
				: "";
			frappe.msgprint({
				title: __("{0}: {1}", [result.processor, __(result.status)]),
				message:
					frappe.utils.escape_html(result.message || "") +
					payment +
					"<br>" +
					__("Payment Confirmation: {0}", [link("Payment Confirmation", result.name)]),
				indicator:
					{ Booked: "green", Waiting: "blue", Refused: "red" }[result.status] ||
					"orange",
			});
		},
	});
};
