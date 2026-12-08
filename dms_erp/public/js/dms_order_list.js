// One invoice for several orders, from the Sales Order list. Added to ERPNext's own list settings
// rather than replacing them.

(() => {
	const settings = (frappe.listview_settings["Sales Order"] = frappe.listview_settings["Sales Order"] || {});
	const onload = settings.onload;
	settings.onload = function (listview) {
		if (onload) onload.call(this, listview);
		listview.page.add_actions_menu_item(
			__("Create One Invoice"),
			async () => {
				const orders = listview.get_checked_items(true);
				const { message } = await frappe.call({ method: "dms_erp.sales.order_api.create_consolidated_sales_invoice", args: { orders }, freeze: true });
				listview.clear_checked_items();
				if (message && message.id) frappe.set_route("Form", "Sales Invoice", message.id);
			},
			false
		);
	};
})();
