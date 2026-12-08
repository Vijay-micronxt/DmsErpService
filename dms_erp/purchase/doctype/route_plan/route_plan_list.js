frappe.listview_settings["Route Plan"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Plan Pickup"), () => dms_erp.pickup.new_pickup());
	},
};
