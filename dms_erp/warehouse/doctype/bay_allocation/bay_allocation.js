frappe.ui.form.on("Bay Allocation", {
	refresh(frm) {
		const wh = dms_erp.warehouse;
		if (frm.is_new()) {
			// Saving a hand-filled form would receive nothing, so receiving is the only way in.
			frm.disable_save();
			frm.set_intro(__("Use Receive Stock. It takes the goods into stock and records which bays they went to."));
			frm.add_custom_button(__("Receive Stock"), () => wh.receive_stock()).addClass("btn-primary");
			return;
		}
		["inward_truck", "total_qty", "status", "lines", "shortage_qty", "damaged_qty"].forEach((field) =>
			frm.set_df_property(field, "read_only", 1)
		);
		if (frm.doc.status !== "Placed") {
			frm.add_custom_button(__("Confirm Put-away"), () =>
				frappe.confirm(__("Has the material been placed in the bays listed?"), async () => {
					await wh.write("allocation_api.confirm_putaway", { allocation: frm.doc.name });
					frm.reload_doc();
				})
			).addClass("btn-primary");
		}
		// No custom print buttons: the form's own Print menu uses the print formats set up for Bay Allocation.
	},
});
