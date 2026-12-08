// Bays are Warehouse records; these are the bay actions of the staff app on the native form.

frappe.ui.form.on("Warehouse", {
	refresh(frm) {
		// Worked out from the sizes on save (warehouse/bay_api.on_warehouse_validate).
		const sized = frm.doc.custom_length_mm && frm.doc.custom_width_mm && frm.doc.custom_height_mm;
		frm.set_df_property("custom_capacity_boxes", "read_only", sized ? 1 : 0);
		frm.set_df_property("custom_dimensions", "read_only", sized ? 1 : 0);
		if (frm.is_new()) return;
		if (frm.doc.is_group) {
			frm.add_custom_button(__("Create Bays"), () => dms_erp.warehouse.create_bays({ parent_warehouse: frm.doc.name }));
		} else if (frm.doc.custom_bay_code) {
			frm.add_custom_button(__("Move Stock"), () => dms_erp.warehouse.move_stock({ from_bay: frm.doc.name }));
			frm.add_custom_button(__("Bay Map"), () => frappe.set_route("dms-bay-map"));
		}
	},
});
