// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("Polish Payments Settings", {
	setup(frm) {
		frm.set_query("mode_of_payment", "payment_method_map", () => ({
			filters: { enabled: 1 },
		}));
		frm.set_query("bank_transfer_mode_of_payment", () => ({ filters: { enabled: 1 } }));
	},

	refresh(frm) {
		frm.add_custom_button(__("Add Missing Payment Methods"), () =>
			frm.trigger("add_payment_methods")
		);
	},

	add_payment_methods(frm) {
		frm.call({
			doc: frm.doc,
			method: "get_missing_payment_method_rows",
			freeze: true,
			callback: (r) => {
				const { rows = [], errors = [] } = r.message || {};
				rows.forEach((row) => frm.add_child("payment_method_map", row));
				frm.refresh_field("payment_method_map");
				if (rows.length) frm.dirty();
				const message = errors.length
					? __("Couldn't read every shop: {0}", [
							errors.map((error) => frappe.utils.escape_html(error)).join("; "),
					  ])
					: rows.length
					? __("{0} payment methods added. Save to keep them.", [rows.length])
					: __("Every payment method of the shops is in the map");
				frappe.show_alert({ message, indicator: errors.length ? "orange" : "green" });
			},
		});
	},
});
