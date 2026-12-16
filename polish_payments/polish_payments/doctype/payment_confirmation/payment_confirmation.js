// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("Payment Confirmation", {
	refresh(frm) {
		// An issue the checks found (a total that rose, a refund, a request the processor refused), which only a person settles
		if (
			frm.doc.issue &&
			!frm.doc.issue_checked_on &&
			frappe.model.can_create("Payment Entry")
		) {
			frm.add_custom_button(__("Mark Issue Dealt With"), () =>
				frappe.confirm(__("Has the issue ({0}) been settled?", [__(frm.doc.issue)]), () =>
					frappe
						.xcall(
							"polish_payments.polish_payments.doctype.payment_confirmation.payment_confirmation.mark_issue_checked",
							{ name: frm.doc.name }
						)
						.then(() => frm.reload_doc())
				)
			);
		}
	},
});
