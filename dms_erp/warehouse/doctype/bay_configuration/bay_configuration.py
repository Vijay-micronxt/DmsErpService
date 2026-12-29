import frappe
from frappe import _
from frappe.model.document import Document


class BayConfiguration(Document):
	def validate(self):
		if self.applies_to == "series rule":
			if not (self.series or "").strip():
				frappe.throw(_("A series rule needs the bay series it allows, for example C, D."))
			if (self.tiles_under_mm or 0) <= 0 and (self.lot_up_to_boxes or 0) <= 0:
				frappe.throw(_("A series rule needs a tile size or a lot size to apply to."))
			return
		if self.applies_to == "wall":
			if (self.wall_max_boxes or 0) <= 0:
				frappe.throw(_("A wall configuration needs the number of boxes one wall bay holds."))
			if not (self.series or "").strip():
				frappe.throw(_("A wall configuration needs the bay series that have a wall bay, for example A, B."))
		if self.applies_to == "floor":
			if (self.floor_max_pile_mm or 0) < 0 or (self.floor_stack_boxes or 0) < 0 or (self.interlock_below_mm or 0) < 0:
				frappe.throw(_("The highest pile, the most boxes in a stack and the interlock size cannot be negative."))
			if not self.floor_method:
				frappe.throw(_("A floor configuration is either Interlocked or Flat. Pick the Stacking Method."))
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
