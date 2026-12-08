from frappe.model.document import Document

from dms_erp.purchase.coordinates import check_pair


class DMSPurchaseSettings(Document):
	def validate(self):
		check_pair(self, "route_origin_latitude", "route_origin_longitude")
