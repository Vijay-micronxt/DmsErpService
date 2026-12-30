// Batch details in ERP Desk -- the same answer the staff app's Stock View shows (warehouse/batch_api.py):
// what the batch is, where its boxes are, who has claimed it and where it has gone. One dialog,
// opened from the Batch form and from the Warehouse Scan page, so it reads the same wherever it is asked for.

frappe.provide("dms_erp.warehouse");

(() => {
	const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
	const qty = (item, boxes) => esc(dms_erp.qty_text([{ item, qty: boxes }]));
	const date = (value) => (value ? esc(frappe.datetime.str_to_user(value)) : "—");
	const kg = (value) => (value == null ? "—" : `${Number(value).toLocaleString("en-IN", { maximumFractionDigits: 2 })} kg`);
	const link = (doctype, name) => `<a href="/app/${frappe.router.slug(doctype)}/${encodeURIComponent(name)}">${esc(name)}</a>`;

	const table = (heads, rows, empty) =>
		rows.length
			? `<table class="table table-bordered table-sm"><thead><tr>${heads.map((h) => `<th>${h}</th>`).join("")}</tr></thead>
				<tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table>`
			: `<p class="text-muted">${empty}</p>`;

	const facts = (d) =>
		[
			[__("Item"), `${esc(d.itemCode)}${d.itemName ? ` — ${esc(d.itemName)}` : ""}`],
			d.itemGroup ? [__("Item Group"), esc(d.itemGroup)] : null,
			[__("Manufacturing Date"), date(d.manufacturingDate)],
			d.expiryDate ? [__("Expiry Date"), date(d.expiryDate)] : null,
			d.supplier ? [__("Supplier"), esc(d.supplier)] : null,
			[
				__("Weight per Box"),
				d.weightPerBoxKg == null
					? "—"
					: `${kg(d.weightPerBoxKg)} <span class="text-muted">(${d.weightSource === "batch" ? __("this batch's own") : __("the item's standard weight")})</span>`,
			],
			[__("Boxes in Stock"), qty(d.itemCode, d.totalBoxes)],
			[__("Total Weight"), kg(d.totalWeightKg)],
		]
			.filter(Boolean)
			.map(([label, value]) => `<div class="row" style="padding:3px 0"><div class="col-xs-5 text-muted">${label}</div><div class="col-xs-7">${value}</div></div>`)
			.join("");

	dms_erp.warehouse.show_batch_details = async (item, batch) => {
		const d = await frappe.call({
			method: "dms_erp.warehouse.batch_api.get_batch_details",
			args: { item, batch },
			type: "GET",
		}).then((r) => r.message);

		const dialog = new frappe.ui.Dialog({ title: __("Batch {0}", [d.batchNumber]), size: "large" });
		dialog.$body.html(`
			${facts(d)}
			<h5 style="margin-top:16px">${__("Where it is")}</h5>
			${table(
				[__("Bay"), __("Boxes"), __("Weight"), __("Since")],
				d.where.map((w) => [esc(w.bayCode) + (w.damageType ? ` <span class="text-muted">(${esc(w.damageType)})</span>` : ""), qty(d.itemCode, w.boxes), kg(w.weightKg), date(w.storedAt)]),
				__("None in stock.")
			)}
			<h5>${__("Waiting to be picked")}</h5>
			${table(
				[__("Order"), __("Ordered"), __("Allocated"), __("Status")],
				d.openPicks.map((p) => [link("Sales Order", p.orderNumber), qty(d.itemCode, p.qty), qty(d.itemCode, p.allocated), esc(p.status)]),
				__("No open pick names this batch.")
			)}
			<h5>${__("Recently delivered")}</h5>
			${table(
				[__("Delivery Note"), __("Date"), __("Dealer"), __("Boxes")],
				d.recentDeliveries.map((x) => [link("Delivery Note", x.deliveryNote), date(x.date), esc(x.dealer), qty(d.itemCode, x.qty)]),
				__("Nothing from this batch has been delivered yet.")
			)}`);
		dialog.show();
	};

	frappe.ui.form.on("Batch", {
		refresh(frm) {
			if (frm.is_new() || !frm.doc.item) return;
			frm.add_custom_button(__("Batch Details"), () => dms_erp.warehouse.show_batch_details(frm.doc.item, frm.doc.name));
		},
	});
})();
