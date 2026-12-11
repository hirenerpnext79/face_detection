// Copyright (c) 2026, Hns Face Biometric and contributors
// For license information, please see license.txt

frappe.ui.form.on("Hns Face Biometric Log", {
	refresh(frm) {
		frm.page.clear_primary_action();
		frm.disable_save();
	}
});