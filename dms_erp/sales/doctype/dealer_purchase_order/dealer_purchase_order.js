// The PO's file, the automatic check's findings and the review steps, as on the staff app's PO page.

frappe.ui.form.on("Dealer Purchase Order", {
	refresh(frm) {
		if (frm.is_new()) {
			frm.set_intro(__("To add a PO with its file, use Add Dealer PO on the list."));
			return;
		}
		const helper = dms_erp.dealer_po;
		const api = async (method, args) => {
			if (frm.is_dirty()) await frm.save();
			await frappe.call({ method: `dms_erp.sales.customer_po.${method}`, args: { name: frm.doc.name, ...args }, freeze: true });
			frm.reload_doc();
		};

		if (frm.doc.po_file) frm.add_custom_button(__("View PO File"), () => helper.view(frm.doc.name));
		show_findings(frm);
		if (!helper.can_write()) return;

		// The file cannot change once an order has been made from it (customer_po.replace_file).
		if (!frm.doc.sales_order) {
			frm.add_custom_button(frm.doc.po_file ? __("Replace File") : __("Attach PO File"), () => helper.attach(frm.doc.name, () => frm.reload_doc()));
		}
		if (!frm.doc.po_file) return;
		frm.add_custom_button(__("Check Again"), () => api("recheck_dealer_po"));
		if (frm.doc.status !== "Reviewed") frm.add_custom_button(__("Mark Reviewed"), () => api("review_dealer_po")).addClass("btn-primary");
		if (frm.doc.follow_up_status === "Open") {
			frm.add_custom_button(__("Close Follow-up"), () =>
				frappe.prompt(
					[
						{ fieldname: "status", fieldtype: "Select", label: __("Outcome"), options: ["Followed up", "Not needed"], default: "Followed up", reqd: 1 },
						{ fieldname: "note", fieldtype: "Small Text", label: __("What came of it"), reqd: 1 },
					],
					(values) => api("set_po_follow_up", values),
					__("Close Follow-up")
				)
			);
		}
	},
});

function show_findings(frm) {
	frm.$wrapper.find(".dms-po-flags").closest(".form-dashboard-section").remove();
	let result = null;
	try {
		result = JSON.parse(frm.doc.check_result || "null");
	} catch (error) {
		return;
	}
	if (!result || !(result.flags || []).length) return;

	const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
	const KIND = {
		missing: __("Not on the PO"),
		qty_diff: __("Quantity differs"),
		extra: __("Only on the PO"),
		unmatched: __("Item not recognised"),
		unreadable: __("Could not be read"),
	};
	const rows = result.flags
		.map((f) => `<tr><td>${esc(KIND[f.type] || f.type)}</td><td>${esc(f.item || f.printed)}</td><td class="text-right">${esc(f.inquiryQty)}</td><td class="text-right">${esc(f.poQty)}</td></tr>`)
		.join("");
	frm.dashboard.add_section(
		`<table class="table table-bordered table-sm dms-po-flags">
			<tr><th>${__("Finding")}</th><th>${__("Item")}</th><th class="text-right">${__("Asked")}</th><th class="text-right">${__("On PO")}</th></tr>${rows}
		</table>`,
		__("Check findings")
	);
	frm.dashboard.show();
}
