import frappe
from frappe import _
from frappe.model.document import Document


class BayConfiguration(Document):
	def validate(self):
		seen = set()
		for row in self.sizes or []:
			if (row.width_mm or 0) <= 0 or (row.height_mm or 0) <= 0:
				frappe.throw(_("Row {0}: tile width and height must be more than 0.").format(row.idx))
			# 600 x 1200 and 1200 x 600 are the same tile turned round.
			key = tuple(sorted((round(row.width_mm), round(row.height_mm))))
			if key in seen:
				frappe.throw(_("Row {0}: {1} x {2} is listed twice.").format(row.idx, round(row.width_mm), round(row.height_mm)))
			seen.add(key)
		if self.applies_to == "stand" and (self.bay_height_mm or 0) <= 0 and self.match_by_height:
			frappe.throw(_("A stand configuration applied by bay height needs a bay height."))
		if (self.highest_tile_mm or 0) < 0:
			frappe.throw(_("Highest tile cannot be negative."))
