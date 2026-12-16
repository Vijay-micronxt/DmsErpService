// ISS-2026-00791: puts a series' details (supplier, size, thickness, finish, colour, pieces per box...) onto
// the items of that series. Preview first; fill-blanks by default, overwrite only when ticked.

frappe.ui.form.on("Product Series", {
	refresh(frm) {
		const roles = ["DMS Purchase", "DMS Management", "System Manager"];
		if (frm.is_new() || !roles.some((r) => frappe.user.has_role(r))) return;
		frm.add_custom_button(__("Apply Details to Items"), () => dms_series_details_dialog(frm));
	},
});

async function dms_series_details_dialog(frm, overwrite = 0) {
	if (frm.is_dirty()) await frm.save();
	const { message: preview } = await frappe.call({ method: "dms_erp.catalog.series_details.preview_series_details", type: "GET", args: { series: frm.doc.name, overwrite } });
	const options = preview.items.map((row) => {
		const changes = row.changes.map((c) => `${c.label}: ${c.old ?? __("blank")} → ${c.new}${c.overwrite ? " (" + __("overwrite") + ")" : ""}`).join(", ");
		return { label: frappe.utils.escape_html(`${row.itemName} — ${changes}`), value: row.item, checked: 1 };
	});
	const dialog = new frappe.ui.Dialog({
		title: __("Apply Details to Items"),
		size: "extra-large",
		fields: [
			{ fieldname: "overwrite", fieldtype: "Check", label: __("Also overwrite details the item already has"), default: overwrite,
				change() { const v = dialog.get_value("overwrite") ? 1 : 0; if (v !== overwrite) { dialog.hide(); dms_series_details_dialog(frm, v); } } },
			{ fieldname: "info", fieldtype: "HTML", options: preview.items.length ? "" : `<p class="text-muted">${__("Every item in this series already has the series details.")}</p>` },
			{ fieldname: "items", fieldtype: "MultiCheck", options, select_all: true, columns: 1, hidden: preview.items.length ? 0 : 1 },
		],
		primary_action_label: __("Apply"),
		primary_action: async () => {
			const items = dialog.get_value("items");
			if (!items || !items.length) return frappe.msgprint(__("Choose at least one item."));
			const { message } = await frappe.call({ method: "dms_erp.catalog.series_details.apply_series_details", args: { series: frm.doc.name, items, overwrite: dialog.get_value("overwrite") ? 1 : 0 }, freeze: true });
			dialog.hide();
			frappe.show_alert({ message: __("Details applied to {0} items", [message.applied]), indicator: "green" });
		},
	});
	dialog.show();
}
