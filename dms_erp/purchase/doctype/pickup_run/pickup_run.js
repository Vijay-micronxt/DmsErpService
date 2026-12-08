frappe.ui.form.on("Pickup Run", {
	refresh(frm) {
		const pk = dms_erp.pickup;
		if (frm.is_new()) return pk.new_form(frm);
		// Status follows the buttons; a dispatched run's booking is history.
		frm.set_df_property("status", "read_only", 1);
		if (frm.doc.status !== "Draft") {
			["supplier", "vehicle_type", "transporter_vehicle", "vehicle_number", "lines"].forEach((f) => frm.set_df_property(f, "read_only", 1));
		} else {
			frm.add_custom_button(__("Add Ready Material"), () => pk.add_material(frm));
		}
		pk.status_buttons(frm, "pickup_run_api.advance_pickup_run_status", "pickup_run");
	},
});
