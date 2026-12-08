frappe.listview_settings["Dealer Purchase Order"] = {
	onload(listview) {
		if (!dms_erp.dealer_po.can_write()) return;
		listview.page.add_inner_button(__("Add Dealer PO"), () => dms_erp.dealer_po.add());
	},
};
