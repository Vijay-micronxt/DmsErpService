frappe.listview_settings["Reorder Plan"] = {
	onload(listview) {
		if (!frappe.user.has_role(["DMS Purchase", "DMS Management", "System Manager"])) return;
		listview.page.add_inner_button(__("Generate Reorder Plan"), async () => {
			const { message } = await frappe.call({
				method: "dms_erp.purchase.reorder_plan_api.generate_reorder_plan",
				freeze: true,
				freeze_message: __("Working out what to reorder..."),
			});
			frappe.set_route("Form", "Reorder Plan", message.id);
		});
	},
};
