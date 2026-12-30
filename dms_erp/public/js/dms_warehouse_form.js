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

// A floor or buffer bay has no stand: only its length and width matter, and what it holds comes from its floor area and
// the floor rows in Bay Configuration. A main bay on a stand needs its height, margins and clearance too.
function dmsHasNoStand(frm) {
	return frm.doc.custom_bay_type === "buffer" || (frm.doc.custom_bay_type === "main" && frm.doc.custom_bay_placement === "floor");
}

// What this bay is, in words, at the top of its form, so nobody has to read the fields to find out.
function dmsExplainBay(frm) {
	if (frm.is_new() || frm.doc.is_group || !frm.doc.custom_bay_code) return;
	const type = frm.doc.custom_bay_type;
	const cap = frm.doc.custom_capacity_boxes ? __("About {0} boxes.", [format_number(frm.doc.custom_capacity_boxes, null, 0)]) : "";
	let text;
	if (type === "wall") {
		text = __("Wall bay: a narrow strip beside a main bay where one small lot leans on the wall. It holds one stack, up to the box count on the Wall row in Bay Configuration.");
	} else if (type === "buffer") {
		text = __("Buffer bay: it has no stand. Boxes are piled on the floor in stacks, for small lots of short tiles. Only length and width are needed; what it holds comes from the floor rows in Bay Configuration.") + " " + cap;
	} else if (type === "main" && frm.doc.custom_bay_placement === "floor") {
		text = __("Floor bay: it has no stand. Boxes are piled on the floor in interlocked or flat stacks. Only length and width are needed; what it holds comes from the floor rows in Bay Configuration.") + " " + cap;
	} else if (type === "main") {
		text = __("Stand bay: boxes stand on edge and lean on the stand, slot after slot along the length. Its height decides which sizes it takes (Bay Configuration, Bays by height).") + " " + cap;
	}
	if (text) frm.set_intro(text, "blue");
}

// A saved bay's length, width and height are fixed in the ground, so they change only with the owner's approval
// (warehouse/bay_api.py: Bay Size Change). Management may still edit them in the form; for everyone else the
// fields are read-only and Request size change asks for it. Management's own change is applied and logged.
const DMS_LOCKED_SIZES = ["custom_length_mm", "custom_width_mm", "custom_height_mm"];

// A bay's sizes are stored in millimetres (warehouse/units.py) but are entered and shown in the unit chosen beside
// each one, as in the staff app. These are the same factors as units.py's MM_PER_UNIT, and the same defaults.
const DMS_MM_PER_UNIT = { mm: 1, cm: 10, m: 1000, inch: 25.4, ft: 304.8 };
const DMS_SIZE_FIELDS = {
	custom_length_mm: { unit: "custom_length_unit", fallback: "ft", label: "Bay Length" },
	custom_width_mm: { unit: "custom_width_unit", fallback: "ft", label: "Bay Width" },
	custom_height_mm: { unit: "custom_height_unit", fallback: "ft", label: "Bay Height" },
	custom_slot_gap_mm: { unit: "custom_slot_gap_unit", fallback: "mm", label: "Gap Between Slots" },
	custom_top_clearance_mm: { unit: "custom_top_clearance_unit", fallback: "mm", label: "Top Clearance" },
};

function dmsUnitOf(frm, fieldname) {
	const spec = DMS_SIZE_FIELDS[fieldname];
	const unit = frm.doc[spec.unit] || spec.fallback;
	return DMS_MM_PER_UNIT[unit] ? unit : spec.fallback;
}

function dmsRound(value) {
	return Math.round(value * 1000) / 1000;
}

function dmsFromMm(frm, fieldname, mm) {
	return dmsRound(mm / DMS_MM_PER_UNIT[dmsUnitOf(frm, fieldname)]);
}

function dmsToMm(frm, fieldname, value) {
	return dmsRound(value * DMS_MM_PER_UNIT[dmsUnitOf(frm, fieldname)]);
}

// Makes each size field type and read in its chosen unit while the document keeps holding millimetres, so nothing
// the server relies on changes. The control's own parse/format are wrapped once; the unit is read live each time, so
// changing a "Shown In" box only changes how the number reads.
function dmsShowSizesInUnits(frm) {
	Object.keys(DMS_SIZE_FIELDS).forEach((fieldname) => {
		const control = frm.fields_dict[fieldname];
		if (!control) return;
		if (!control.__dms_units) {
			control.__dms_units = true;
			const parse = control.parse;
			const format = control.format_for_input;
			control.parse = function (value) {
				const typed = parse.call(this, value);
				return typed === null || typed === undefined ? typed : dmsToMm(frm, fieldname, typed);
			};
			control.format_for_input = function (mm) {
				if (mm === null || mm === undefined || mm === "" || isNaN(Number(mm))) return format.call(this, mm);
				return format.call(this, dmsFromMm(frm, fieldname, Number(mm)));
			};
			// What a read-only field shows (a locked size for someone who may not edit it).
			control.df.formatter = (mm) => (mm === null || mm === undefined || mm === "" ? "" : String(dmsFromMm(frm, fieldname, Number(mm))));
		}
		frm.set_df_property(fieldname, "label", `${__(DMS_SIZE_FIELDS[fieldname].label)} (${dmsUnitOf(frm, fieldname)})`);
		frm.refresh_field(fieldname);
	});
}

// Only a System Manager changes bays (warehouse/bay_api.BAY_EDIT_ROLES); everyone else sees them read-only.
function dmsIsOwner() {
	return frappe.user.has_role("System Manager");
}

function dmsRequestSizeChange(frm) {
	const owner = dmsIsOwner();
	const stand = !dmsHasNoStand(frm);
	const d = new frappe.ui.Dialog({
		title: __("Request size change for {0}", [frm.doc.custom_bay_code]),
		fields: [
			{ fieldname: "length", fieldtype: "Float", label: __("Length ({0})", [dmsUnitOf(frm, "custom_length_mm")]), reqd: 1, default: dmsFromMm(frm, "custom_length_mm", frm.doc.custom_length_mm) },
			{ fieldname: "width", fieldtype: "Float", label: __("Width ({0})", [dmsUnitOf(frm, "custom_width_mm")]), reqd: 1, default: dmsFromMm(frm, "custom_width_mm", frm.doc.custom_width_mm) },
			...(stand
				? [{ fieldname: "height", fieldtype: "Float", label: __("Height ({0})", [dmsUnitOf(frm, "custom_height_mm")]), reqd: 1, default: dmsFromMm(frm, "custom_height_mm", frm.doc.custom_height_mm) }]
				: []),
			{
				fieldname: "reason", fieldtype: "Small Text", label: __("Why is it changing?"), reqd: owner ? 0 : 1,
				description: owner ? "" : __("The owner approves this before it takes effect."),
			},
		],
		primary_action_label: owner ? __("Change") : __("Send for approval"),
		primary_action: async (v) => {
			const r = await frappe.xcall("dms_erp.warehouse.bay_api.update_bay", {
				code: frm.doc.custom_bay_code,
				patch: {
						lengthMm: dmsToMm(frm, "custom_length_mm", v.length),
						widthMm: dmsToMm(frm, "custom_width_mm", v.width),
						...(stand ? { heightMm: dmsToMm(frm, "custom_height_mm", v.height) } : {}),
					},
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

const dmsUnitChanged = (frm) => dmsShowSizesInUnits(frm);

frappe.ui.form.on("Warehouse", {
	custom_length_unit: dmsUnitChanged,
	custom_width_unit: dmsUnitChanged,
	custom_height_unit: dmsUnitChanged,
	custom_slot_gap_unit: dmsUnitChanged,
	custom_top_clearance_unit: dmsUnitChanged,
	setup(frm) {
		frm.set_query("custom_bay_config", () => ({ filters: { applies_to: ["!=", "series rule"] } }));
		frm.set_query("custom_wall_of", () => ({ filters: { custom_bay_type: "main", is_group: 0 } }));
	},
	custom_bay_code(frm) {
		dmsApplyBufferRule(frm);
		dmsDefaultParent(frm);
	},
	custom_is_door_bay: dmsApplyBufferRule,
	custom_bay_type(frm) {
		dmsBufferDefaults(frm);
		dmsExplainBay(frm);
	},
	custom_bay_placement: dmsExplainBay,
	refresh(frm) {
		dmsShowSizesInUnits(frm);
		const needed = dmsHasNoStand(frm) ? DMS_LOCKED_SIZES.slice(0, 2) : DMS_LOCKED_SIZES;
		const has_sizes = !frm.is_new() && !frm.doc.is_group && needed.every((f) => frm.doc[f] > 0);
		if (has_sizes) {
			needed.forEach((f) => frm.set_df_property(f, "read_only", dmsIsOwner() ? 0 : 1));
			if (dmsIsOwner()) frm.add_custom_button(__("Request size change"), () => dmsRequestSizeChange(frm));
		}
		frm.__dms_was_buffer = frm.doc.custom_bay_type === "buffer";
		// Worked out from the sizes on save (warehouse/bay_api.on_warehouse_validate).
		const sized = frm.doc.custom_length_mm && frm.doc.custom_width_mm && (dmsHasNoStand(frm) || frm.doc.custom_height_mm);
		frm.set_df_property("custom_capacity_boxes", "read_only", sized ? 1 : 0);
		frm.set_df_property("custom_dimensions", "read_only", sized ? 1 : 0);
		// A bay is read-only for everyone but a System Manager; the server refuses their save as well.
		if (frm.doc.custom_bay_code && !frm.doc.is_group && !dmsIsOwner()) frm.disable_form();
		dmsExplainBay(frm);
		if (frm.is_new()) return;
		if (frm.doc.is_group) {
			if (dmsIsOwner()) frm.add_custom_button(__("Create Bays"), () => dms_erp.warehouse.create_bays({ parent_warehouse: frm.doc.name }));
		} else if (frm.doc.custom_bay_code) {
			frm.add_custom_button(__("Move Stock"), () => dms_erp.warehouse.move_stock({ from_bay: frm.doc.name }));
			frm.add_custom_button(__("Bay Map"), () => frappe.set_route("dms-bay-map"));
		}
	},
});
