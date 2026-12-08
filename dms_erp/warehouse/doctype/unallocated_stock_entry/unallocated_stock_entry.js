frappe.ui.form.on("Unallocated Stock Entry", {
	refresh(frm) {
		["status", "resolved_allocation", "scanned_by", "scanned_at"].forEach((field) =>
			frm.set_df_property(field, "read_only", 1)
		);
		if (frm.is_new() || frm.doc.status !== "Pending") return;
		const wh = dms_erp.warehouse;
		frm.add_custom_button(__("Allocate to Bay"), () =>
			frappe.prompt(
				[
					{
						fieldname: "bay",
						fieldtype: "Link",
						options: "Warehouse",
						label: __("Bay"),
						reqd: 1,
						get_query: () => ({ filters: { is_group: 0, custom_bay_code: ["is", "set"] } }),
					},
					{ fieldname: "supplier", fieldtype: "Link", options: "Supplier", label: __("Supplier"), reqd: 1 },
				],
				async ({ bay, supplier }) => {
					const codes = await wh.bay_codes([bay]);
					await wh.write("unallocated_stock_api.allocate_unallocated_stock", { entry: frm.doc.name, bay: codes[bay], supplier });
					frm.reload_doc();
				},
				__("Allocate to Bay"),
				__("Receive")
			)
		).addClass("btn-primary");
		frm.add_custom_button(__("Mark Consolidated"), () =>
			frappe.prompt(
				{ fieldname: "remarks", fieldtype: "Small Text", label: __("Merged into which stock?"), reqd: 1 },
				async ({ remarks }) => {
					await wh.write("unallocated_stock_api.consolidate_unallocated_stock", { entry: frm.doc.name, remarks });
					frm.reload_doc();
				},
				__("Mark Consolidated")
			)
		);
	},
});
