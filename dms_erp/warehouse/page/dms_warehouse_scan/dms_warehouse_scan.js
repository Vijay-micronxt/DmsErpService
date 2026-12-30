// The staff app's Scan screen, in ERP Desk. Three ways to use it, chosen at the top:
//   Look Up and Act  scan a bay or a box and act on what it is: confirm a put-away, move stock,
//                    check what a bay holds (with a count to compare against the system's).
//   Picking          pick one open task: scan the box, it is checked against the task, then confirm.
//   Dispatch         load an order: scan each box against its lines, then confirm the dispatch.
// A hand scanner types into the box and presses Enter; "Use Camera" reads the label with the device
// camera. Whatever is read goes through the same check as a typed code.

frappe.pages["dms-warehouse-scan"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Warehouse Scan"), single_column: true });
	const wh = dms_erp.warehouse;
	const esc = wh.esc;
	let last = "";

	const MODES = { act: __("Look Up and Act"), pick: __("Picking"), dispatch: __("Dispatch") };
	let mode = "act";
	// What the picking and dispatch modes are working on, kept across scans.
	const pick = { task: null, scanned: false };
	const load = { order: null, lines: [], loaded: {}, unpicked: [] };

	const $body = $(`<div style="max-width:720px;padding:16px 0">
		<input type="text" class="form-control input-lg" placeholder="${__("Type or scan a code, then press Enter")}">
		<div class="dms-scan-result" style="margin-top:16px"></div></div>`).appendTo(page.body);
	const $input = $body.find("input");
	const $result = $body.find(".dms-scan-result");

	const mode_field = page.add_field({
		fieldname: "mode",
		fieldtype: "Select",
		label: __("Mode"),
		options: Object.values(MODES).join("\n"),
		default: MODES.act,
		change() {
			mode = Object.keys(MODES).find((key) => MODES[key] === mode_field.get_value()) || "act";
			start_mode();
		},
	});

	$input.on("keydown", (e) => {
		if (e.key !== "Enter" || !$input.val().trim()) return;
		handle($input.val().trim());
		$input.val("");
	});
	page.set_primary_action(__("Use Camera"), () => {
		new frappe.ui.Scanner({ dialog: true, multiple: false, on_scan: (data) => handle(data.decodedText) });
	});
	page.add_inner_button(__("Record Unallocated Stock"), () => frappe.new_doc("Unallocated Stock Entry"));

	const qty = (item, boxes) => esc(dms_erp.qty_text([{ item, qty: boxes }]));
	const button = (label, run, style = "btn-default") =>
		$(`<button class="btn btn-sm ${style}" style="margin-right:8px">${label}</button>`).on("click", run);
	const sales_read = (method, args) =>
		frappe.call({ method: `dms_erp.sales.${method}`, args, type: "GET" }).then((r) => r.message);
	const alert_box = (ok, text) => `<div class="alert alert-${ok ? "success" : "danger"}" style="margin-top:12px">${esc(text)}</div>`;

	function handle(code) {
		if (mode === "pick") return pick_scan(code);
		if (mode === "dispatch") return dispatch_scan(code);
		return scan(code);
	}

	function start_mode() {
		$result.empty();
		if (mode === "pick") pick_start();
		else if (mode === "dispatch") dispatch_start();
		$input.trigger("focus");
	}

	// ---- Look Up and Act ----------------------------------------------------------------------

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
		const [lots, waiting_lines] = await Promise.all([
			wh.read("stock_api.list_stock", { bay: bay.id }),
			frappe.db.get_list("Bay Allocation", {
				filters: [["Bay Allocation", "status", "!=", "Placed"], ["Bay Allocation Line", "bay", "=", bay.id]],
				fields: [
					"name",
					"`tabBay Allocation Line`.item as item",
					"`tabBay Allocation Line`.batch_no as batch_no",
					"`tabBay Allocation Line`.qty as qty",
				],
				limit: 100,
			}),
		]);
		// One entry per slip, listing what it puts in this bay.
		const slips = {};
		for (const line of waiting_lines) (slips[line.name] ||= []).push(line);
		const waiting = Object.entries(slips).map(([name, lines]) => ({ name, lines }));
		section(__("Waiting for put-away"), waiting, __("Nothing waiting."), (a) => [
			`<a href="/app/bay-allocation/${encodeURIComponent(a.name)}">${esc(a.name)}</a><br>${a.lines
				.map((l) => `${esc(l.item)} · ${esc(l.batch_no)} · ${qty(l.item, l.qty)}`)
				.join("<br>")}`,
			button(__("Confirm Put-away"), async () => {
				await wh.write("allocation_api.confirm_putaway", { allocation: a.name });
				again();
			}, "btn-primary"),
		]);
		// The staff app's Bay Audit: type what is physically there and see the difference. The count is
		// for checking only -- like the staff app, nothing is saved from it.
		section(__("In this bay"), lots, __("Empty bay"), (l) => {
			const $variance = $('<span class="text-muted" style="display:inline-block;min-width:56px;text-align:right;margin:0 8px"></span>');
			const $count = $(`<input type="number" min="0" class="form-control input-sm" style="width:90px;display:inline-block" placeholder="${__("Count")}">`).on("input", () => {
				const counted = $count.val();
				if (counted === "") return $variance.text("");
				const diff = Number(counted) - l.boxes;
				$variance
					.text(diff === 0 ? __("Match") : diff > 0 ? `+${diff}` : `${diff}`)
					.css("color", diff === 0 ? "var(--green-600, #2f855a)" : "var(--red-600, #c53030)");
			});
			const action = $('<span style="display:flex;align-items:center;white-space:nowrap;margin-left:12px"></span>')
				.append($count, $variance)
				.append(button(__("Details"), () => dms_erp.warehouse.show_batch_details(l.itemCode, l.batchNumber)))
				.append(button(__("Move"), () => wh.move_stock({ from_bay: l.bayId, item: l.itemCode, batch_no: l.batchNumber }, again)));
			return [`${esc(l.itemCode)} · ${esc(l.batchNumber)} · ${__("System")}: ${qty(l.itemCode, l.boxes)}`, action];
		});
	}

	async function show_item(lot) {
		$result.find(".alert").text(`${lot.itemCode} · ${lot.batchNumber}`);
		const [lots, picks] = await Promise.all([
			wh.read("stock_api.list_stock", { item: lot.itemCode }),
			frappe.db.get_list("Pick Task", {
				filters: { item: lot.itemCode, status: ["!=", "Picked"] },
				fields: ["name", "sales_order", "qty", "allocated_qty"],
				limit: 20,
			}),
		]);
		const same = lots.filter((l) => l.batchNumber === lot.batchNumber);
		const codes = same.length ? await wh.bay_codes(same.map((l) => l.bayId)) : {};
		section(__("Where it is"), same, __("No stock."), (l) => [
			`${esc(codes[l.bayId] || l.bayId)} · ${qty(l.itemCode, l.boxes)}`,
			$("<span></span>")
				.append(button(__("Batch Details"), () => dms_erp.warehouse.show_batch_details(l.itemCode, l.batchNumber)))
				.append(button(__("Move"), () => wh.move_stock({ from_bay: l.bayId, item: l.itemCode, batch_no: l.batchNumber }, again))),
		]);
		section(__("Waiting to be picked"), picks, __("No open pick for this item."), (p) => [
			`<a href="/app/sales-order/${encodeURIComponent(p.sales_order)}">${esc(p.sales_order)}</a> · ${qty(lot.itemCode, p.qty)}`,
			button(__("Mark Picked"), async () => {
				// A scan is what got here, so it is recorded as scanned; stock is allocated first if the
				// task had none, exactly as the Picking mode does.
				await confirm_pick({ id: p.name, allocated: p.allocated_qty, qty: p.qty, itemCode: lot.itemCode, orderNumber: p.sales_order, batchNumber: lot.batchNumber }, true);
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

	// ---- Picking ------------------------------------------------------------------------------

	// Nothing is saved until the server has allocated real stock (or the task already had some); the
	// server refuses a pick with nothing allocated, and records whether a scan backed this one.
	async function confirm_pick(task, scanned) {
		let allocated = flt(task.allocated);
		if (allocated <= 0) allocated = flt((await frappe.xcall("dms_erp.sales.picking_api.auto_allocate", { task: task.id })).allocated);
		if (allocated <= 0) {
			frappe.msgprint({
				title: __("Nothing to pick"),
				indicator: "red",
				message: __("No stock of {0} is on hand to pick for {1}.", [task.itemCode, task.orderNumber]),
			});
			return false;
		}
		const patch = { status: "Picked", scanned };
		if (task.batchNumber) patch.batchNumber = task.batchNumber;
		await frappe.xcall("dms_erp.sales.picking_api.patch_task", { task: task.id, patch });
		const short = flt(task.qty) - allocated;
		frappe.show_alert({
			message: short > 0
				? __("{0} · {1} picked, but {2} boxes short of the order.", [task.orderNumber, task.itemCode, short])
				: __("{0} · {1} marked picked.", [task.orderNumber, task.itemCode]),
			indicator: short > 0 ? "orange" : "green",
		});
		return true;
	}

	async function pick_start() {
		$result.html(`<p class="text-muted">${__("Loading pick tasks…")}</p>`);
		const [pending, allocated, done] = await Promise.all([
			sales_read("picking_api.list_pick_tasks", { status: "Pending", limit: 100 }),
			sales_read("picking_api.list_pick_tasks", { status: "Allocated", limit: 100 }),
			sales_read("picking_api.list_pick_tasks", { status: "Picked", limit: 8 }),
		]);
		const tasks = [...pending.items, ...allocated.items];
		pick.task = tasks.find((t) => pick.task && t.id === pick.task.id) || tasks[0] || null;
		pick.scanned = false;

		$result.empty();
		if (!tasks.length) $result.append(`<p class="text-muted">${__("No open pick tasks — all clear.")}</p>`);
		else {
			const $select = $(`<select class="form-control input-lg" style="margin-bottom:12px"></select>`);
			for (const t of tasks) {
				$select.append(`<option value="${esc(t.id)}">${esc(t.orderNumber)} · ${esc(t.itemCode)} · ${qty(t.itemCode, t.qty)}</option>`);
			}
			$select.val(pick.task.id).on("change", () => {
				pick.task = tasks.find((t) => t.id === $select.val());
				pick.scanned = false;
				render_pick_task();
			});
			$result.append(`<h5>${__("Pick Task")}</h5>`, $select, '<div class="dms-pick-task"></div><div class="dms-pick-result"></div><div class="dms-pick-confirm"></div>');
			render_pick_task();
		}
		// What already went through, so staff can see it without leaving the page.
		const $recent = $(`<h5 style="margin-top:24px">${__("Recently picked")}</h5>`).appendTo($result);
		if (!done.items.length) $(`<p class="text-muted">${__("Nothing picked yet.")}</p>`).insertAfter($recent);
		else {
			const $list = $("<div></div>").appendTo($result);
			for (const t of done.items) {
				$('<div class="frappe-card" style="padding:10px;margin-bottom:6px"></div>')
					.html(`${esc(t.orderNumber)} · ${esc(t.itemCode)} · ${qty(t.itemCode, t.qty)}<br><span class="text-muted">${t.scanned ? __("scanned") : __("confirmed by hand")}${t.batchNumber ? ` · ${__("batch")} ${esc(t.batchNumber)}` : ""} · ${frappe.datetime.str_to_user(t.updatedAt)}</span>`)
					.appendTo($list);
			}
		}
	}

	async function render_pick_task() {
		const t = pick.task;
		const $card = $result.find(".dms-pick-task");
		const suggested = t.suggestedBayId ? (await wh.bay_codes([t.suggestedBayId]))[t.suggestedBayId] : "";
		$card.html(`<div class="frappe-card" style="padding:10px"><b>${esc(t.itemCode)}</b> · ${qty(t.itemCode, t.qty)}${t.itemGroup ? ` · ${esc(t.itemGroup)}` : ""}<br>
			<span class="text-muted">${esc(t.orderNumber)}${t.batchNumber ? ` · ${__("batch")} ${esc(t.batchNumber)}` : ""}${suggested ? ` · ${__("from")} ${esc(suggested)}` : ""}</span></div>`);
		$result.find(".dms-pick-result").empty();
		render_pick_confirm();
	}

	function render_pick_confirm() {
		const $confirm = $result.find(".dms-pick-confirm").empty();
		// A scan is the check; this button is the confirmation, so staff without a working scanner (or a
		// label that cannot be read) are not stuck. Whether a scan backed it is saved with the pick.
		$confirm.append(
			button(pick.scanned ? __("Confirm Pick") : __("Confirm Picked Without Scanning"), async () => {
				if (await confirm_pick(pick.task, pick.scanned)) pick_start();
			}, pick.scanned ? "btn-primary" : "btn-default").css({ "margin-top": "12px" })
		);
	}

	async function pick_scan(code) {
		const t = pick.task;
		const $out = $result.find(".dms-pick-result");
		if (!t) return frappe.show_alert({ message: __("There is no open pick task to scan against."), indicator: "orange" });
		const found = await wh.read("allocation_api.resolve_scan", { code });
		pick.scanned = false;
		if (!found.ok || found.kind !== "item") {
			$out.html(alert_box(false, found.ok ? __("Scan an item code.") : found.message));
			return render_pick_confirm();
		}
		const lot = found.lot;
		const item_match = lot.itemCode === t.itemCode;
		const batch_match = !t.batchNumber || t.batchNumber === lot.batchNumber;
		if (!item_match || !batch_match) {
			$out.html(alert_box(false, __("Mismatch — the pick list expects {0}{1}, scanned {2} · {3}.", [t.itemCode, t.batchNumber ? ` · ${t.batchNumber}` : "", lot.itemCode, lot.batchNumber])));
			return render_pick_confirm();
		}
		// The right item from another bay is still a match (dispatch draws from what is really on hand,
		// not from the suggested bay), so these are notes, not a refusal.
		const codes = await wh.bay_codes([lot.bayId, t.suggestedBayId].filter(Boolean));
		const notes = [__("Lot is in {0} with {1}.", [codes[lot.bayId] || lot.bayId, dms_erp.qty_text([{ item: lot.itemCode, qty: lot.boxes }])])];
		if (t.suggestedBayId && t.suggestedBayId !== lot.bayId) notes.push(__("Suggested bay was {0}.", [codes[t.suggestedBayId] || t.suggestedBayId]));
		if (lot.boxes < t.qty) notes.push(__("This lot has less than the {0} needed — take the rest from another lot.", [dms_erp.qty_text([{ item: t.itemCode, qty: t.qty }])]));
		pick.scanned = true;
		$out.html(alert_box(true, `${__("Correct — {0} matches {1}.", [lot.itemCode, t.orderNumber])} ${notes.join(" ")}`));
		render_pick_confirm();
	}

	// ---- Dispatch -----------------------------------------------------------------------------

	async function dispatch_start() {
		$result.html(`<p class="text-muted">${__("Loading orders…")}</p>`);
		const ready = await sales_read("order_api.list_orders", { stage: "Ready to Dispatch", limit: 100 });
		const orders = ready.items;
		$result.empty();
		if (!orders.length) return $result.append(`<p class="text-muted">${__("No orders are Ready to Dispatch.")}</p>`);
		const $select = $(`<select class="form-control input-lg" style="margin-bottom:12px"></select>`);
		for (const o of orders) {
			const n = o.lines.filter((l) => !l.dropShip).length;
			$select.append(`<option value="${esc(o.id)}">${esc(o.number)} · ${n} ${n === 1 ? __("item") : __("items")}</option>`);
		}
		$select.on("change", () => select_order(orders.find((o) => o.id === $select.val())));
		$result.append(`<h5>${__("Order Ready to Dispatch")}</h5>`, $select, '<div class="dms-load"></div>');
		select_order(orders[0]);
	}

	async function select_order(order) {
		load.order = order;
		// Lines a supplier delivers to the dealer are never loaded here.
		load.lines = order.lines.filter((l) => !l.dropShip);
		load.loaded = {};
		const picks = await sales_read("picking_api.list_pick_tasks", { order: order.number, limit: 100 });
		load.unpicked = picks.items.filter((t) => t.status !== "Picked");
		render_load();
	}

	const all_loaded = () => load.lines.every((l) => (load.loaded[l.itemCode] || 0) >= l.qty);

	function render_load(message) {
		const $load = $result.find(".dms-load").empty();
		if (load.unpicked.length) {
			$load.append(`<div class="alert alert-warning">${__("Not picked yet: {0}. Dispatch is refused until every line is marked picked — do that in Picking mode first.", [esc(load.unpicked.map((t) => t.itemCode).join(", "))])}</div>`);
		}
		const $lines = $('<div class="frappe-card" style="padding:10px;margin-bottom:12px"></div>').appendTo($load);
		for (const l of load.lines) {
			const done = load.loaded[l.itemCode] || 0;
			const $row = $('<div class="flex justify-between align-center" style="padding:4px 0"></div>').appendTo($lines);
			$row.append(`<span>${esc(l.itemCode)}</span>`);
			$row.append(
				$(`<span class="${done >= l.qty ? "text-success" : "text-muted"}" style="margin:0 12px;margin-left:auto">${qty(l.itemCode, done)} / ${qty(l.itemCode, l.qty)}</span>`)
			);
			// Without a working scanner staff confirm the line by hand instead of being stuck.
			$row.append(button(done >= l.qty ? __("Undo") : __("Confirm Loaded"), () => {
				load.loaded[l.itemCode] = done >= l.qty ? 0 : l.qty;
				render_load();
			}));
		}
		if (message) $load.append(message);
		$load.append(
			button(all_loaded() ? __("Confirm Dispatch") : __("Scan or Confirm Every Line First"), confirm_dispatch, "btn-primary").prop("disabled", !all_loaded())
		);
	}

	async function dispatch_scan(code) {
		const order = load.order;
		if (!order) return frappe.show_alert({ message: __("Choose an order first."), indicator: "orange" });
		const found = await wh.read("allocation_api.resolve_scan", { code });
		if (!found.ok || found.kind !== "item") return render_load(alert_box(false, found.ok ? __("Scan an item code.") : found.message));
		const lot = found.lot;
		const line = load.lines.find((l) => l.itemCode === lot.itemCode);
		if (!line) return render_load(alert_box(false, __("Mismatch — {0} isn't on {1}.", [lot.itemCode, order.number])));
		const already = load.loaded[line.itemCode] || 0;
		// Every box carries its own sticker, so a scan is one box. The label's QR names the lot (item, batch,
		// bay), whose stock is many boxes: adding that would load the whole lot in one scan.
		if (already + 1 > line.qty) {
			return render_load(alert_box(false, __("Over quantity — {0} ordered {1} of {2}, already scanned {3}.", [order.number, dms_erp.qty_text([{ item: line.itemCode, qty: line.qty }]), line.itemCode, dms_erp.qty_text([{ item: line.itemCode, qty: already }])])));
		}
		load.loaded[line.itemCode] = already + 1;
		render_load(alert_box(true, __("Confirmed — {0} · 1 box loaded for {1} ({2} of {3}).", [lot.itemCode, order.number, dms_erp.qty_text([{ item: lot.itemCode, qty: already + 1 }]), dms_erp.qty_text([{ item: lot.itemCode, qty: line.qty }])])));
	}

	// The same transport details the Sales Order's own Dispatch step asks for (dms_order_actions.js).
	function confirm_dispatch() {
		const order = load.order;
		const dialog = new frappe.ui.Dialog({
			title: __("Dispatch {0}", [order.number]),
			fields: [
				{ fieldname: "delivery_mode", fieldtype: "Select", label: __("Who Carries It"), options: ["", "Our Transporter", "Dealer Own Vehicle"], default: order.deliveryMode },
				{ fieldname: "transporter", fieldtype: "Link", options: "Transporter", label: __("Transporter"), depends_on: "eval:doc.delivery_mode=='Our Transporter'" },
				{ fieldname: "vehicle", fieldtype: "Data", label: __("Vehicle Number"), default: order.vehicle },
				{ fieldname: "driver_mobile", fieldtype: "Data", label: __("Driver Mobile"), default: order.driverMobile },
				{ fieldname: "lr_no", fieldtype: "Data", label: __("LR Number") },
			],
			primary_action_label: __("Confirm Dispatch"),
			primary_action: async (values) => {
				const args = Object.fromEntries(Object.entries(values).filter(([, v]) => v));
				if (args.delivery_mode !== "Our Transporter") delete args.transporter;
				await frappe.xcall("dms_erp.sales.order_api.advance_order_stage", {
					order: order.id,
					next_stage: "Dispatched",
					note: "Confirmed via warehouse scan",
					...args,
				});
				dialog.hide();
				frappe.show_alert({ message: __("{0} marked Dispatched.", [order.number]), indicator: "green" });
				dispatch_start();
			},
		});
		dialog.show();
	}

	wrapper.focus_input = () => $input.trigger("focus");
};

frappe.pages["dms-warehouse-scan"].on_page_show = (wrapper) => wrapper.focus_input && wrapper.focus_input();
