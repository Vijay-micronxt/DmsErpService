frappe.listview_settings["Bay Allocation"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Receive Stock"), () => dms_erp.warehouse.receive_stock());
	},
};
