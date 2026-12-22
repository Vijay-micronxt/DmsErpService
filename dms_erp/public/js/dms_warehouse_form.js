// Bays are Warehouse records; these are the bay actions of the staff app on the native form.

// A door bay, or a code ending in A after its number (B6A, C10A), is a buffer bay. The server applies the same
// rule on save (warehouse/bay_api.on_warehouse_validate); this only shows it while the form is open.
function dmsApplyBufferRule(frm) {
	if (frm.doc.is_group) return;
	const code = (frm.doc.custom_bay_code || "").replace(/\s+/g, "");
	const buffer = /^[A-Z]+\d+A$/i.test(code) || frm.doc.custom_is_door_bay;
	if (buffer && ["", "main", undefined, null].includes(frm.doc.custom_bay_type)) {
		frm.set_value("custom_bay_type", "buffer");
	}
}

// A bay that becomes a buffer starts with both ticks on; they only show for buffer bays.
function dmsBufferDefaults(frm) {
	if (frm.doc.custom_bay_type === "buffer" && frm.__dms_was_buffer === false) {
		frm.set_value("custom_is_door_bay", 1);
		frm.set_value("custom_takes_small_lots", 1);
	}
	frm.__dms_was_buffer = frm.doc.custom_bay_type === "buffer";
}

// The building a bay is in follows its code's series: A and B in 256/6, C and D in 256/7 (utils.SERIES_WAREHOUSE).
const DMS_SERIES_WAREHOUSE = { A: "Godown No 256/6 Kalkere", B: "Godown No 256/6 Kalkere", C: "Godown No 256/7 Kalkere", D: "Godown No 256/7 Kalkere" };

function dmsDefaultParent(frm) {
	if (frm.doc.is_group || frm.doc.parent_warehouse) return;
	const match = (frm.doc.custom_bay_code || "").replace(/\s+/g, "").toUpperCase().match(/^([A-Z]+)\d/);
	const name = match && DMS_SERIES_WAREHOUSE[match[1]];
	if (!name) return;
	frappe.db.get_value("Warehouse", { warehouse_name: name, is_group: 1 }, "name").then((r) => {
		if (r.message && r.message.name && !frm.doc.parent_warehouse) frm.set_value("parent_warehouse", r.message.name);
	});
}

// A saved bay's length, width and height are fixed in the ground, so they change only with the owner's approval
// (warehouse/bay_api.py: Bay Size Change). Management may still edit them in the form; for everyone else the
// fields are read-only and Request size change asks for it. Management's own change is applied and logged.
const DMS_LOCKED_SIZES = ["custom_length_mm", "custom_width_mm", "custom_height_mm"];

function dmsIsOwner() {
	return frappe.user.has_role("DMS Management") || frappe.user.has_role("System Manager");
}

function dmsRequestSizeChange(frm) {
	const owner = dmsIsOwner();
	const d = new frappe.ui.Dialog({
		title: __("Request size change for {0}", [frm.doc.custom_bay_code]),
		fields: [
			{ fieldname: "length", fieldtype: "Float", label: __("Length (mm)"), reqd: 1, default: frm.doc.custom_length_mm },
			{ fieldname: "width", fieldtype: "Float", label: __("Width (mm)"), reqd: 1, default: frm.doc.custom_width_mm },
			{ fieldname: "height", fieldtype: "Float", label: __("Height (mm)"), reqd: 1, default: frm.doc.custom_height_mm },
			{
				fieldname: "reason", fieldtype: "Small Text", label: __("Why is it changing?"), reqd: owner ? 0 : 1,
				description: owner ? "" : __("The owner approves this before it takes effect."),
			},
		],
		primary_action_label: owner ? __("Change") : __("Send for approval"),
		primary_action: async (v) => {
			const r = await frappe.xcall("dms_erp.warehouse.bay_api.update_bay", {
				code: frm.doc.custom_bay_code,
				patch: { lengthMm: v.length, widthMm: v.width, heightMm: v.height },
				reason: v.reason || "",
			});
			d.hide();
			if (r && r.approvalRequired) {
				frappe.show_alert({ message: __("Sent to the owner. The bay keeps its size until it is approved."), indicator: "orange" });
			} else {
				frappe.show_alert({ message: __("Size changed."), indicator: "green" });
			}
			frm.reload_doc();
		},
	});
	d.show();
}

frappe.ui.form.on("Warehouse", {
	setup(frm) {
		frm.set_query("custom_bay_config", () => ({ filters: { applies_to: ["!=", "series rule"] } }));
		frm.set_query("custom_wall_of", () => ({ filters: { custom_bay_type: "main", is_group: 0 } }));
	},
	custom_bay_code(frm) {
		dmsApplyBufferRule(frm);
		dmsDefaultParent(frm);
	},
	custom_is_door_bay: dmsApplyBufferRule,
	custom_bay_type: dmsBufferDefaults,
	refresh(frm) {
		const has_sizes = !frm.is_new() && !frm.doc.is_group && DMS_LOCKED_SIZES.every((f) => frm.doc[f] > 0);
		if (has_sizes) {
			DMS_LOCKED_SIZES.forEach((f) => frm.set_df_property(f, "read_only", dmsIsOwner() ? 0 : 1));
			frm.add_custom_button(__("Request size change"), () => dmsRequestSizeChange(frm));
		}
		frm.__dms_was_buffer = frm.doc.custom_bay_type === "buffer";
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
