// Dealer Purchase Orders in ERP Desk: add one with its file, from its own list or from the inquiry,
// quotation or order it is for. The file goes to the same upload methods the staff app uses, which
// check it and store it privately; Desk's own attach control would do neither.

(() => {
	frappe.provide("dms_erp.dealer_po");
	const po = dms_erp.dealer_po;
	const PATH = "/api/method/dms_erp.sales.customer_po.";
	const WRITE = ["DMS Sales", "DMS Management", "System Manager"];
	const LINK_FIELD = { Inquiry: "inquiry", Quotation: "quotation", "Sales Order": "sales_order" };

	po.can_write = () => frappe.user.has_role(WRITE);

	async function upload(method, fields, file) {
		const form = new FormData();
		form.append("file", file);
		Object.entries(fields).forEach(([key, value]) => value && form.append(key, value));
		frappe.dom.freeze(__("Uploading..."));
		try {
			const response = await fetch(PATH + method, { method: "POST", headers: { "X-Frappe-CSRF-Token": frappe.csrf_token, Accept: "application/json" }, body: form });
			const body = await response.json();
			if (!response.ok) {
				const messages = JSON.parse(body._server_messages || "[]").map((m) => JSON.parse(m).message);
				frappe.throw(messages.join("<br>") || __("The upload failed."));
			}
			return body.message;
		} finally {
			frappe.dom.unfreeze();
		}
	}

	function file_dialog(title, fields, on_file) {
		const dialog = new frappe.ui.Dialog({
			title,
			fields: [...fields, { fieldname: "file_area", fieldtype: "HTML", options: `<label>${__("PO file (JPG, PNG or PDF)")}</label><input type="file" class="form-control dms-po-file" accept=".jpg,.jpeg,.png,.pdf">` }],
			primary_action_label: __("Upload"),
			primary_action: async (values) => {
				const file = dialog.$wrapper.find(".dms-po-file")[0].files[0];
				if (!file) return frappe.msgprint(__("Choose the file first."));
				const result = await on_file(file, values);
				dialog.hide();
				return result;
			},
		});
		dialog.show();
	}

	po.add = (defaults = {}) =>
		file_dialog(
			__("Add Dealer PO"),
			[
				{ fieldname: "dealer", fieldtype: "Link", options: "Customer", label: __("Dealer"), default: defaults.dealer, description: __("Not needed when linked to a document below.") },
				{ fieldname: "inquiry", fieldtype: "Link", options: "Inquiry", label: __("Inquiry"), default: defaults.inquiry },
				{ fieldname: "quotation", fieldtype: "Link", options: "Quotation", label: __("Quotation"), default: defaults.quotation },
				{ fieldname: "sales_order", fieldtype: "Link", options: "Sales Order", label: __("Sales Order"), default: defaults.sales_order },
				{ fieldname: "customer_po_number", fieldtype: "Data", label: __("Dealer PO Number") },
			],
			async (file, values) => {
				const created = await upload("create_dealer_po", values, file);
				frappe.set_route("Form", "Dealer Purchase Order", created.id);
			}
		);

	po.attach = (name, on_done) =>
		file_dialog(__("Attach PO File"), [], async (file) => {
			await upload("replace_dealer_po_file", { name }, file);
			on_done();
		});

	po.view = async (name) => {
		// Opened before the request so the browser does not treat it as an unwanted pop-up.
		const tab = window.open("", "_blank");
		if (!tab) return frappe.msgprint(__("Allow pop-ups to view the PO."));
		const { message } = await frappe.call({ method: "dms_erp.sales.customer_po.get_dealer_po_file", args: { name }, type: "GET" });
		const bytes = Uint8Array.from(atob(message.data), (c) => c.charCodeAt(0));
		tab.location.href = URL.createObjectURL(new Blob([bytes], { type: message.mime }));
	};

	// The PO button on an inquiry, quotation or order: open the one on file, else add one.
	async function refresh(frm) {
		if (frm.is_new() || frm.doc.docstatus === 2) return;
		const name = frm.doc.name;
		const { message: found } = await frappe.call({ method: "dms_erp.sales.customer_po.get_dealer_po_for", args: { doctype: frm.doctype, name }, type: "GET" });
		if (frm.doc.name !== name) return; // another document was opened meanwhile
		if (found.id) {
			frm.add_custom_button(__("Dealer PO"), () => frappe.set_route("Form", "Dealer Purchase Order", found.id), __("View"));
		} else if (po.can_write()) {
			frm.add_custom_button(__("Attach Dealer PO"), () => po.add({ [LINK_FIELD[frm.doctype]]: name }), __("Actions"));
		}
	}

	Object.keys(LINK_FIELD).forEach((doctype) => frappe.ui.form.on(doctype, { refresh }));
})();
