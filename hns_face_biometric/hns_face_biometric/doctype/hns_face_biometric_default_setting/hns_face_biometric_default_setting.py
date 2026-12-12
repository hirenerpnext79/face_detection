# Copyright (c) 2026, Hns Face Biometric and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class HnsFaceBiometricDefaultSetting(Document):
	def validate(self):
		if self.similarity_score is not None:
			score = float(self.similarity_score)
			if score <= 0 or score > 1:
				frappe.throw("Similarity Score must be greater than 0 and at most 1 (for example, 0.60).")
