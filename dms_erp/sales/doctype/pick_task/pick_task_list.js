frappe.listview_settings["Pick Task"] = {
	add_fields: ["status", "qty", "allocated_qty", "confirmed_by_scan"],
	// The same three states and colours as the staff app's Picking screen.
	get_indicator(doc) {
		if (doc.status === "Picked") return [doc.confirmed_by_scan ? __("Picked (scanned)") : __("Picked"), "green", "status,=,Picked"];
		if (doc.status === "Allocated") return [__("Allocated"), "orange", "status,=,Allocated"];
		return [__("Pending"), "gray", "status,=,Pending"];
	},
	onload(listview) {
		const open_rows = () => listview.get_checked_items().filter((row) => row.status !== "Picked");
		const finish = () => {
			listview.clear_checked_items();
			listview.refresh();
		};
		listview.page.add_actions_menu_item(__("Auto Allocate"), async () => {
			for (const row of open_rows()) await frappe.xcall("dms_erp.sales.picking_api.auto_allocate", { task: row.name });
			finish();
		}, false);
		listview.page.add_actions_menu_item(__("Mark Picked"), async () => {
			// Nothing can be picked until something is allocated; say which ones were left, not fail half way.
			const rows = open_rows();
			const skipped = rows.filter((row) => !flt(row.allocated_qty));
			for (const row of rows.filter((r) => flt(r.allocated_qty) > 0)) {
				await frappe.xcall("dms_erp.sales.picking_api.patch_task", { task: row.name, patch: { status: "Picked" } });
			}
			if (skipped.length) {
				frappe.msgprint({
					title: __("Not picked"),
					indicator: "orange",
					message: __("Nothing is allocated for {0} task(s) yet, so they were left as they are. Use Auto Allocate first.", [skipped.length]),
				});
			}
			finish();
		}, false);
	},
};
