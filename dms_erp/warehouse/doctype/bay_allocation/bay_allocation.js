// Where each lot goes and how to keep it there, in the words the person on the floor needs: the kind of bay (stand,
// floor, buffer, wall) and, for a floor or buffer bay, the stacking instruction. Same text the suggestion showed.
async function show_putaway_guide(frm) {
	const placed = frm.doc.status === "Placed";
	frm.set_intro(
		placed
			? __("Put-away is confirmed: the boxes are in the bays below.")
			: __("Stock is received. Next: print the box stickers (Print menu), place each lot as shown below, then press Confirm Put-away."),
		placed ? "green" : "blue"
	);
	const guide = await frappe.call({ method: "dms_erp.warehouse.allocation_api.get_putaway_guide", args: { allocation: frm.doc.name }, type: "GET" }).then((r) => r.message || []);
	const field = frm.fields_dict.putaway_guide;
	if (!field) return;
	if (!guide.length) return field.$wrapper.empty();
	const esc = frappe.utils.escape_html;
	const rows = guide
		.map((g) => `<tr><td><b>${esc(g.bay)}</b></td><td>${esc(g.kind)}</td><td>${esc(g.item)}${g.batch ? ` <span class="text-muted">(${esc(g.batch)})</span>` : ""}</td><td style="text-align:right">${esc(g.qty)}</td><td>${esc(g.how)}</td></tr>`)
		.join("");
	field.$wrapper.html(
		`<table class="table table-bordered table-sm" style="background:var(--card-bg)"><thead><tr><th>${__("Bay")}</th><th>${__("Kind")}</th><th>${__("Item")}</th><th style="text-align:right">${__("Boxes")}</th><th>${__("How to keep them")}</th></tr></thead><tbody>${rows}</tbody></table>`
	);
}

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
		show_putaway_guide(frm);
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
