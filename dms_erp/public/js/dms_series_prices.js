// The staff app's "apply series prices to items": lists the items whose price differs from the series
// rates and puts the rates on the ones ticked.

frappe.ui.form.on("Product Series", {
	refresh(frm) {
		const roles = ["DMS Purchase", "DMS Management", "System Manager"];
		if (frm.is_new() || !roles.some((r) => frappe.user.has_role(r))) return;
		frm.add_custom_button(__("Apply Prices to Items"), async () => {
			if (frm.is_dirty()) await frm.save();
			const { message: preview } = await frappe.call({ method: "dms_erp.pricing.series_prices.preview_series_prices", type: "GET", args: { series: frm.doc.name } });
			if (!preview.items.length) {
				frappe.msgprint(__("Every item in this series already has the series prices."));
				return;
			}
			const rates = Object.fromEntries(Object.entries(preview.rates).filter(([, rate]) => rate));
			const options = preview.items.map((row) => {
				const changes = row.changes.map((list) => `${list}: ${row.current[list] ?? __("none")} → ${rates[list]}`).join(", ");
				const warning = row.belowCost.length ? ` (${__("below cost")})` : "";
				return { label: frappe.utils.escape_html(`${row.itemName} — ${changes}${warning}`), value: row.item, checked: 1 };
			});
			const dialog = new frappe.ui.Dialog({
				title: __("Apply Prices to Items"),
				size: "extra-large",
				fields: [{ fieldname: "items", fieldtype: "MultiCheck", options, select_all: true, columns: 1 }],
				primary_action_label: __("Apply"),
				primary_action: async () => {
					const items = dialog.get_value("items");
					const { message } = await frappe.call({ method: "dms_erp.pricing.series_prices.apply_series_prices", args: { series: frm.doc.name, items, rates }, freeze: true });
					dialog.hide();
					frappe.show_alert({ message: __("Prices applied to {0} items", [message.applied]), indicator: "green" });
				},
			});
			dialog.show();
		});
	},
});
