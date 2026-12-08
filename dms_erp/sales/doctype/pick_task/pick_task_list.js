frappe.listview_settings["Pick Task"] = {
	add_fields: ["status"],
	onload(listview) {
		const run = async (method, args) => {
			for (const row of listview.get_checked_items()) {
				if (row.status === "Picked") continue;
				await frappe.xcall(`dms_erp.sales.picking_api.${method}`, { task: row.name, ...args });
			}
			listview.clear_checked_items();
			listview.refresh();
		};
		listview.page.add_actions_menu_item(__("Auto Allocate"), () => run("auto_allocate"), false);
		listview.page.add_actions_menu_item(__("Mark Picked"), () => run("patch_task", { patch: { status: "Picked" } }), false);
	},
};
