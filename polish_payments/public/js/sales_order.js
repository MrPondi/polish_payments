// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		const doc = frm.doc;
		const unpaid =
			doc.docstatus === 1 &&
			!["Closed", "Completed"].includes(doc.status) &&
			flt(doc.advance_paid) < flt(doc.grand_total);
		if (!unpaid || !doc.woocommerce_id || !frappe.model.can_create("Payment Entry")) return;

		// Asks the order's payment processor now, and books the payment if it says it was paid
		frm.add_custom_button(__("Check Payment"), () => {
			frappe.call({
				method: "polish_payments.tasks.check_payments.check_payment",
				args: { sales_order: doc.name },
				freeze: true,
				freeze_message: __("Asking the payment processor..."),
				callback: (r) => {
					const result = r.message;
					if (!result) return;
					const confirmation = frappe.utils.get_form_link(
						"Payment Confirmation",
						result.name,
						true
					);
					const payment = result.payment_entry
						? "<br>" +
						  __("Payment Entry: {0}", [
								frappe.utils.get_form_link(
									"Payment Entry",
									result.payment_entry,
									true
								),
						  ])
						: "";
					frappe.msgprint({
						title: __("{0}: {1}", [result.processor, __(result.status)]),
						message:
							frappe.utils.escape_html(result.message || "") +
							payment +
							"<br>" +
							__("Payment Confirmation: {0}", [confirmation]),
						indicator:
							{ Booked: "green", Waiting: "blue", Refused: "red" }[result.status] ||
							"orange",
					});
					frm.reload_doc();
				},
			});
		});
	},
});
