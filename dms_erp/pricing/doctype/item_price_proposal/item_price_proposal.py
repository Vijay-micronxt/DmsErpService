import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from dms_erp.desk_guard import block_hand_edit


class ItemPriceProposal(Document):
	def validate(self):
		# Approving also publishes the rate as an Item Price and records who approved it.
		block_hand_edit(self, "status", ("Approved",), "Use Approve Price.")
		# A negative cost lowers the landing cost, and with it the price proposed to dealers. Margin may
		# be negative: clearance stock is sold below cost.
		costs = ("purchase_cost", "freight", "loading", "insurance_pct", "handling", "other_costs")
		if any(flt(self.get(field)) < 0 for field in costs):
			frappe.throw(_("Costs and charges can't be negative."), frappe.ValidationError)

	def insurance_amount(self) -> float:
		"""BRD C.7.1: insurance is a % of the basic (purchase) cost, standardised per series."""
		return round((self.purchase_cost or 0) * (self.get("insurance_pct") or 0) / 100, 2)

	def landing_cost(self) -> float:
		"""BRD C.7.1: Basic rate + Freight + Loading + Insurance + Other landed costs
		(handling = unloading at Pacific's end, kept as its own line)."""
		return (
			(self.purchase_cost or 0)
			+ (self.freight or 0)
			+ (self.get("loading") or 0)
			+ self.insurance_amount()
			+ (self.handling or 0)
			+ (self.other_costs or 0)
		)

	def suggested_price(self) -> float:
		return round(self.landing_cost() * (1 + (self.margin_pct or 0) / 100))
