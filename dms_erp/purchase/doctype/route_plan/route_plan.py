from frappe.model.document import Document

from dms_erp.purchase import route_plan_api


class RoutePlan(Document):
	def validate(self):
		route_plan_api.check_plan(self)

	def on_update(self):
		route_plan_api.book_trucks(self)
