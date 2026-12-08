frappe.listview_settings["Pickup Run"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Plan Pickup"), () => dms_erp.pickup.new_pickup());
	},
};
