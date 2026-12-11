// Copyright (c) 2026, Hns Face Biometric and contributors
// For license information, please see license.txt

frappe.ui.form.on("Hns Face Biometric Gate Punching", {
	refresh(frm) {
		frm.add_custom_button(__("Open Live Face Scanner"), function() {
			frappe.set_route("hns-face-biometric-page");
		}).addClass("btn-primary");

		frm.add_custom_button(__("Open in OMS App"), function() {
			window.open("/oms/face-punching", "_blank");
		});
	},
});
