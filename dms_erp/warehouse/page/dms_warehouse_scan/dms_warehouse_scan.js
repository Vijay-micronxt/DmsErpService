// Scan a bay or box code and act on what it is: confirm a put-away, move stock, mark a pick, or check
// what a bay holds. A hand scanner types into the box and presses Enter; a camera can be used too.

frappe.pages["dms-warehouse-scan"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Warehouse Scan"), single_column: true });
	const wh = dms_erp.warehouse;
	const esc = wh.esc;
	let last = "";

	const $body = $(`<div style="max-width:720px;padding:16px 0">
		<input type="text" class="form-control input-lg" placeholder="${__("Type or scan a code, then press Enter")}">
		<div class="dms-scan-result" style="margin-top:16px"></div></div>`).appendTo(page.body);
	const $input = $body.find("input");
	const $result = $body.find(".dms-scan-result");

	$input.on("keydown", (e) => {
		if (e.key !== "Enter" || !$input.val().trim()) return;
		scan($input.val().trim());
		$input.val("");
	});
	page.set_primary_action(__("Use Camera"), () => {
		new frappe.ui.Scanner({ dialog: true, multiple: false, on_scan: (data) => scan(data.decodedText) });
	});
	page.add_inner_button(__("Record Unallocated Stock"), () => frappe.new_doc("Unallocated Stock Entry"));

	const qty = (item, boxes) => esc(dms_erp.qty_text([{ item, qty: boxes }]));
	const button = (label, run, style = "btn-default") =>
		$(`<button class="btn btn-sm ${style}" style="margin-right:8px">${label}</button>`).on("click", run);

	async function scan(code) {
		last = code;
		// Looking a box up adds up the stock ledger, which takes a few seconds on a large site.
		$result.html(`<p class="text-muted">${__("Looking up…")}</p>`);
		const found = await wh.read("allocation_api.resolve_scan", { code });
		$result.html(`<div class="alert alert-${found.ok ? "success" : "danger"}"></div>`);
		if (!found.ok) return $result.find(".alert").text(found.message);
		if (found.kind === "bay") await show_bay(found.bay);
		else await show_item(found.lot);
		$input.trigger("focus");
	}

	const again = () => scan(last);

	async function show_bay(bay) {
		$result.find(".alert").text(`${bay.code} — ${bay.type}`);
		const [lots, waiting] = await Promise.all([
			wh.read("stock_api.list_stock", { bay: bay.id }),
			frappe.db.get_list("Bay Allocation", {
				filters: [["Bay Allocation", "status", "!=", "Placed"], ["Bay Allocation Line", "bay", "=", bay.id]],
				fields: ["name", "item", "batch_no", "total_qty"],
				limit: 20,
			}),
		]);
		section(__("Waiting for put-away"), waiting, __("Nothing waiting."), (a) => [
			`<a href="/app/bay-allocation/${encodeURIComponent(a.name)}">${esc(a.name)}</a> · ${esc(a.item)} · ${esc(a.batch_no)} · ${qty(a.item, a.total_qty)}`,
			button(__("Confirm Put-away"), async () => {
				await wh.write("allocation_api.confirm_putaway", { allocation: a.name });
				again();
			}, "btn-primary"),
		]);
		section(__("In this bay"), lots, __("Empty bay"), (l) => [
			`${esc(l.itemCode)} · ${esc(l.batchNumber)} · ${qty(l.itemCode, l.boxes)}`,
			button(__("Move"), () => wh.move_stock({ from_bay: l.bayId, item: l.itemCode, batch_no: l.batchNumber }, again)),
		]);
	}

	async function show_item(lot) {
		$result.find(".alert").text(`${lot.itemCode} · ${lot.batchNumber}`);
		const [lots, picks] = await Promise.all([
			wh.read("stock_api.list_stock", { item: lot.itemCode }),
			frappe.db.get_list("Pick Task", {
				filters: { item: lot.itemCode, status: ["!=", "Picked"] },
				fields: ["name", "sales_order", "qty"],
				limit: 20,
			}),
		]);
		const same = lots.filter((l) => l.batchNumber === lot.batchNumber);
		const codes = same.length ? await wh.bay_codes(same.map((l) => l.bayId)) : {};
		section(__("Where it is"), same, __("No stock."), (l) => [
			`${esc(codes[l.bayId] || l.bayId)} · ${qty(l.itemCode, l.boxes)}`,
			button(__("Move"), () => wh.move_stock({ from_bay: l.bayId, item: l.itemCode, batch_no: l.batchNumber }, again)),
		]);
		section(__("Waiting to be picked"), picks, __("No open pick for this item."), (p) => [
			`<a href="/app/sales-order/${encodeURIComponent(p.sales_order)}">${esc(p.sales_order)}</a> · ${qty(lot.itemCode, p.qty)}`,
			button(__("Mark Picked"), async () => {
				await frappe.xcall("dms_erp.sales.picking_api.patch_task", {
					task: p.name,
					patch: { status: "Picked", batchNumber: lot.batchNumber },
				});
				again();
			}, "btn-primary"),
		]);
	}

	function section(title, rows, empty, render) {
		const $section = $(`<h5>${title}</h5>`).appendTo($result);
		if (!rows.length) return $(`<p class="text-muted">${empty}</p>`).insertAfter($section);
		const $list = $("<div></div>").appendTo($result);
		for (const row of rows) {
			const [text, action] = render(row);
			$('<div class="flex justify-between align-center frappe-card" style="padding:10px;margin-bottom:6px"></div>')
				.append(`<span>${text}</span>`)
				.append(action)
				.appendTo($list);
		}
	}

	wrapper.focus_input = () => $input.trigger("focus");
};

frappe.pages["dms-warehouse-scan"].on_page_show = (wrapper) => wrapper.focus_input && wrapper.focus_input();
