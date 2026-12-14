// Copyright (c) 2026, Hns Face Biometric and contributors
// For license information, please see license.txt

function sync_biometric_default_flags(frm, source_field) {
	if (source_field === "is_face_biometric_setting_apply" && frm.doc.is_face_biometric_setting_apply) {
		frm.set_value("manual_mode", 0);
		frm.set_value("auto_detect", 1);
	} else if (source_field === "manual_mode" && frm.doc.manual_mode) {
		frm.set_value("is_face_biometric_setting_apply", 0);
		frm.set_value("auto_detect", 0);
	}
}

frappe.ui.form.on("Hns Face Biometric Default Setting", {
	refresh(frm) {
		if (frm.doc.is_face_biometric_setting_apply) {
			if (frm.doc.manual_mode) {
				frm.set_value("manual_mode", 0);
			}
			if (!frm.doc.auto_detect) {
				frm.set_value("auto_detect", 1);
			}
		} else if (frm.doc.manual_mode) {
			if (frm.doc.is_face_biometric_setting_apply) {
				frm.set_value("is_face_biometric_setting_apply", 0);
			}
			if (frm.doc.auto_detect) {
				frm.set_value("auto_detect", 0);
			}
		}
	},
	is_face_biometric_setting_apply(frm) {
		sync_biometric_default_flags(frm, "is_face_biometric_setting_apply");
	},
	manual_mode(frm) {
		sync_biometric_default_flags(frm, "manual_mode");
	},
});
