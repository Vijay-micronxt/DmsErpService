// ISS-2026-00797: the staff app's discount choices and approval route, on ERP Desk's Quotation and Sales Order.
// - "Apply Discount": the preset % from DMS Sales Settings (2, 3, 5 by default) or a typed %, onto every line
//   or the lines ticked in the table.
// - "Submit for Approval": for a saved draft, runs the same call as the staff app's Submit. A discount over
//   the threshold is queued for Management and the draft is submitted when they approve; otherwise it
//   submits at once. Desk's plain Submit refuses an over-threshold discount, as the staff app's does.

(() => {
	const ROLES = ["DMS Sales", "DMS Management", "System Manager"];
	const SUBMIT = {
		Quotation: ["dms_erp.sales.quotation_api.submit_draft_quotation", "quotation"],
		"Sales Order": ["dms_erp.sales.order_api.submit_draft_order", "order"],
	};

	async function apply_discount(frm) {
		const { message } = await frappe.call({ method: "dms_erp.sales.discounts.list_discount_presets", type: "GET" });
		const presets = (message || []).map((p) => `${p}%`);
		const selected = (frm.fields_dict.items.grid.get_selected_children() || []).length;
		const dialog = new frappe.ui.Dialog({
			title: __("Apply Discount"),
			fields: [
				{ fieldname: "preset", fieldtype: "Select", label: __("Discount"), options: [...presets, __("Manual")].join("\n"), default: presets[0] || __("Manual"), reqd: 1 },
				{ fieldname: "manual", fieldtype: "Percent", label: __("Manual %"), depends_on: `eval:doc.preset=='${__("Manual")}'`, mandatory_depends_on: `eval:doc.preset=='${__("Manual")}'` },
				{ fieldname: "scope", fieldtype: "Select", label: __("Lines"), options: selected ? [__("Ticked lines"), __("All lines")].join("\n") : __("All lines"), default: selected ? __("Ticked lines") : __("All lines") },
				{ fieldname: "note", fieldtype: "HTML", options: `<p class="text-muted small">${__("A discount over the approval threshold needs Management approval: use Submit for Approval afterwards.")}</p>` },
			],
			primary_action_label: __("Apply"),
			primary_action(values) {
				const pct = values.preset === __("Manual") ? values.manual : parseFloat(values.preset);
				if (!(pct >= 0 && pct <= 100)) return frappe.msgprint(__("Enter a discount between 0 and 100."));
				const rows = values.scope === __("Ticked lines") ? frm.fields_dict.items.grid.get_selected_children() : frm.doc.items;
				rows.forEach((row) => frappe.model.set_value(row.doctype, row.name, "discount_percentage", pct));
				dialog.hide();
				frappe.show_alert({ message: __("{0}% set on {1} lines. Save to keep it.", [pct, rows.length]), indicator: "green" });
			},
		});
		dialog.show();
	}

	async function submit_for_approval(frm) {
		if (frm.is_dirty()) await frm.save();
		const [method, arg] = SUBMIT[frm.doctype];
		const { message } = await frappe.call({ method, args: { [arg]: frm.doc.name }, freeze: true, freeze_message: __("Submitting...") });
		if (message && message.approvalRequired) {
			frappe.msgprint(__("Sent to Management for approval. This draft is submitted when they approve."));
			frm.reload_doc();
		} else {
			frappe.show_alert({ message: __("Submitted"), indicator: "green" });
			frm.reload_doc();
		}
	}

	for (const doctype of Object.keys(SUBMIT)) {
		frappe.ui.form.on(doctype, {
			refresh(frm) {
				if (frm.doc.docstatus !== 0 || !ROLES.some((r) => frappe.user.has_role(r))) return;
				frm.add_custom_button(__("Apply Discount"), () => apply_discount(frm), __("Discount"));
				if (!frm.is_new()) frm.add_custom_button(__("Submit for Approval"), () => submit_for_approval(frm), __("Discount"));
			},
		});
	}
})();
