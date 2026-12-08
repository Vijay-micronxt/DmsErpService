// Deciding goes through approvals.api.decide_approval, which is what runs the held-back action.

frappe.ui.form.on("Approval Request", {
	refresh(frm) {
		frm.disable_save();
		frm.set_df_property("status", "read_only", 1);
		frm.set_df_property("decision_note", "read_only", 1);
		if (frm.doc.status !== "Pending" || !frappe.user.has_role(["DMS Management", "System Manager"])) return;

		const decide = (decision) =>
			frappe.prompt(
				{ fieldname: "note", fieldtype: "Small Text", label: __("Note") },
				async ({ note }) => {
					await frappe.call({ method: "dms_erp.approvals.api.decide_approval", args: { name: frm.doc.name, decision, note: note || "" }, freeze: true });
					frm.reload_doc();
				},
				decision === "Approved" ? __("Approve") : __("Reject")
			);
		frm.add_custom_button(__("Approve"), () => decide("Approved")).addClass("btn-primary");
		frm.add_custom_button(__("Reject"), () => decide("Rejected"));
		show_change(frm);
	},
});

// Before and after, for a cancel or an amendment.
async function show_change(frm) {
	const name = frm.doc.name;
	const { message: change } = await frappe.call({ method: "dms_erp.approvals.api.preview_approval", args: { name }, type: "GET" });
	if (!change || frm.doc.name !== name) return;

	const esc = frappe.utils.escape_html;
	const table = (title, lines, total) => `
		<div class="col-md-6"><h6>${title}</h6>
		<table class="table table-bordered table-sm">
			<tr><th>${__("Item")}</th><th class="text-right">${__("Qty")}</th><th class="text-right">${__("Rate")}</th><th class="text-right">${__("Amount")}</th></tr>
			${(lines || [])
				.map((l) => `<tr><td>${esc(l.item)}</td><td class="text-right">${l.qty}</td><td class="text-right">${format_number(l.rate, null, 2)}</td><td class="text-right">${format_number(l.amount, null, 2)}</td></tr>`)
				.join("")}
			<tr><th colspan="3">${__("Net total")}</th><th class="text-right">${format_number(total, null, 2)}</th></tr>
		</table></div>`;
	const html = `
		${change.error ? `<p class="text-danger">${esc(change.error)}</p>` : ""}
		<div class="row">${table(__("Now"), change.before, change.beforeNetTotal)}
		${change.kind === "cancel" ? `<div class="col-md-6"><h6>${__("After")}</h6><p>${__("Cancelled")}</p></div>` : table(__("After"), change.after, change.afterNetTotal)}</div>`;
	frm.$wrapper.find(".dms-change").closest(".form-dashboard-section").remove();
	frm.dashboard.add_section(`<div class="dms-change">${html}</div>`, __("What changes"));
	frm.dashboard.show();
}
