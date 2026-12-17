import frappe
from frappe.model.document import Document
from frappe.utils import to_timedelta


class HnsFaceBiometricSetting(Document):
    def validate(self):
        self._validate_unique_scope()
        self._validate_shift_windows()

    def _validate_unique_scope(self):
        filters = {"company": self.company}
        if self.name:
            filters["name"] = ["!=", self.name]
        existing_rows = frappe.db.get_all(
            "Hns Face Biometric Setting",
            filters=filters,
            fields=["name", "branch", "department"],
        )
        target_branch = self.branch or ""
        target_department = self.department or ""
        for row in existing_rows:
            if (row.branch or "") == target_branch and (row.department or "") == target_department:
                scope_parts = [f"Company '{self.company}'"]
                if target_branch:
                    scope_parts.append(f"Branch '{target_branch}'")
                if target_department:
                    scope_parts.append(f"Department '{target_department}'")
                frappe.throw(
                    f"Hns Face Biometric Setting '{row.name}' already exists for {', '.join(scope_parts)}."
                )

    def _validate_shift_windows(self):
        seen_by_category = {}
        for idx, row in enumerate(self.face_biometric_shift_setting or [], start=1):
            from_val = row.get("from")
            to_val = row.to
            if from_val in (None, "") or to_val in (None, ""):
                frappe.throw(f"Row #{idx}: From and To times are required.")

            from_sec = int(to_timedelta(str(from_val)).total_seconds()) % 86400
            to_sec = int(to_timedelta(str(to_val)).total_seconds()) % 86400
            if from_sec >= to_sec:
                frappe.throw(f"Row #{idx}: From time must be earlier than To time.")

            repeat_delay = float(row.repeat_delay or 0)
            if repeat_delay < 0:
                frappe.throw(f"Row #{idx}: Repeat Delay cannot be negative.")

            category = row.punching_category or "Attendance"
            key = (row.shift_type, category)
            for prev_idx, prev_from, prev_to in seen_by_category.get(key, []):
                if from_sec < prev_to and to_sec > prev_from:
                    frappe.throw(
                        f"Row #{idx} ({row.shift_type} - {category}) overlaps with Row #{prev_idx}."
                    )
            seen_by_category.setdefault(key, []).append((idx, from_sec, to_sec))
