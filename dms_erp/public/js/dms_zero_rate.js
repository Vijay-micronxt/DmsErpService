// Goods received at no rate go into stock for nothing, and the only way back is to cancel and amend.
// So ask before an order or receipt with an unpriced row is submitted.

["Purchase Order", "Purchase Receipt"].forEach((doctype) => {
	frappe.ui.form.on(doctype, {
		before_submit(frm) {
			const unpriced = (frm.doc.items || []).filter((row) => !flt(row.rate));
			if (!unpriced.length) return;
			const rows = unpriced
				.slice(0, 10)
				.map((row) => `<li>${__("Row {0}", [row.idx])}: ${frappe.utils.escape_html(row.item_code)}</li>`)
				.join("");
			return new Promise((resolve, reject) => {
				frappe.confirm(
					`${__("{0} item(s) have no rate and will be recorded at zero value.", [unpriced.length])}<ul>${rows}</ul>${__("Submit anyway?")}`,
					resolve,
					reject
				);
			});
		},
	});
});
