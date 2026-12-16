// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.listview_settings["Payment Confirmation"] = {
	get_indicator(doc) {
		const colors = {
			Waiting: "blue",
			Booked: "green",
			"Paid by Hand": "green",
			Refused: "red",
			"Needs Review": "orange",
			"Order Cancelled": "gray",
		};
		return [__(doc.status), colors[doc.status] || "gray", `status,=,${doc.status}`];
	},
};
