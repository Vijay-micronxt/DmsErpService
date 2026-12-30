// Warehouse actions for ERP Desk. Each one calls the same server method the staff app calls, so the
// checks (capacity, blocked bays, roles, stock posting) are written once, on the server.

frappe.provide("dms_erp.warehouse");

(() => {
	const wh = dms_erp.warehouse;
	const API = "dms_erp.warehouse.";
	const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
	const bayQuery = () => ({ filters: { is_group: 0, custom_bay_code: ["is", "set"] } });

	// An empty dialog field must be left out, not sent as "" or "undefined".
	const clean = (args) =>
		Object.fromEntries(Object.entries(args).filter(([, v]) => v !== undefined && v !== null && v !== ""));

	// Read methods accept GET only, and not every Frappe version's xcall passes the type on.
	wh.read = (method, args) =>
		frappe.call({ method: API + method, args: clean(args || {}), type: "GET" }).then((r) => r.message);
	wh.write = (method, args) => frappe.xcall(API + method, clean(args || {}));
	wh.esc = esc;

	wh.bay_codes = async (names) => {
		const rows = await frappe.db.get_list("Warehouse", {
			filters: { name: ["in", names] },
			fields: ["name", "custom_bay_code"],
			limit: names.length || 1,
		});
		return Object.fromEntries(rows.map((row) => [row.name, row.custom_bay_code]));
	};

	wh.all_bays = async () => {
		const bays = [];
		for (;;) {
			const page = await wh.read("bay_api.list_bays", { limit: 200, offset: bays.length });
			bays.push(...page.items);
			if (!page.items.length || bays.length >= page.total) return bays;
		}
	};

	// ---- Receive stock into bays (staff app: Bay Allocation) --------------------------------------

	wh.receive_stock = (preset = {}, on_done) => {
		// One row per item per bay. An item split over two bays is two rows.
		const rows = [];
		let truck_rows = [];
		const d = new frappe.ui.Dialog({
			title: __("Receive Stock into Bays"),
			size: "extra-large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "steps",
					options: `<div class="text-muted small" style="margin-bottom:8px"><b>${__("How this works")}</b><br>
						1. ${__("Pick the Inward Truck: its items and boxes fill in.")}<br>
						2. ${__("Press Suggest Bays: each lot is offered the bays it fits, by tile size and free space (floor bays for short tiles, stand bays for the sizes a stand lists).")}<br>
						3. ${__("Change a bay if you want, then press Check Bays: each row says OK, or why that bay cannot take it.")}<br>
						4. ${__("Press Receive. Then place the boxes as shown on the Bay Allocation and confirm the put-away.")}</div>`,
				},
				{
					fieldname: "inward_truck",
					fieldtype: "Link",
					options: "Inward Truck",
					label: __("Inward Truck"),
					get_query: () => ({ filters: { allocation_slip: ["is", "not set"] } }),
					onchange: () => fill_from_truck(),
				},
				{ fieldname: "supplier", fieldtype: "Link", options: "Supplier", label: __("Supplier"), reqd: 1 },
				{ fieldtype: "Column Break" },
				{ fieldname: "supplier_invoice_no", fieldtype: "Data", label: __("Supplier Invoice No") },
				{ fieldname: "supplier_invoice_date", fieldtype: "Date", label: __("Supplier Invoice Date") },
				{ fieldtype: "Section Break", label: __("Items and Bays") },
				{ fieldname: "suggest", fieldtype: "Button", label: __("Suggest Bays"), click: () => suggest() },
				{ fieldtype: "Column Break" },
				{ fieldname: "check_bays", fieldtype: "Button", label: __("Check Bays"), click: () => check_rows(true) },
				{ fieldtype: "Section Break" },
				{
					fieldname: "rows",
					fieldtype: "Table",
					label: __("Received"),
					description: __("To split an item over two bays, add a row with the same item."),
					in_place_edit: true,
					data: rows,
					get_data: () => rows,
					fields: [
						{ fieldname: "item", fieldtype: "Link", options: "Item", label: __("Item"), in_list_view: 1, reqd: 1, columns: 2 },
						{ fieldname: "batch_no", fieldtype: "Data", label: __("Batch No"), in_list_view: 1, columns: 1 },
						{ fieldname: "bay", fieldtype: "Link", options: "Warehouse", label: __("Bay"), in_list_view: 1, get_query: bayQuery, columns: 2 },
						{ fieldname: "qty", fieldtype: "Float", label: __("Boxes"), in_list_view: 1, columns: 1 },
						{ fieldname: "shortage_qty", fieldtype: "Float", label: __("Short"), in_list_view: 1, columns: 1 },
						{ fieldname: "damaged_qty", fieldtype: "Float", label: __("Damaged"), in_list_view: 1, columns: 1 },
						{ fieldname: "weight_per_box_kg", fieldtype: "Float", label: __("Batch kg/Box"), columns: 1 },
						{ fieldname: "check", fieldtype: "Data", label: __("Bay Check"), read_only: 1, in_list_view: 1, columns: 2 },
					],
				},
				{
					fieldname: "responsibility",
					fieldtype: "Select",
					label: __("Responsibility"),
					options: "\nFactory\nDriver\nAbsorbed",
					description: __("Needed for a shortage or damage. A claim is filed automatically."),
				},
			],
			primary_action_label: __("Receive"),
			primary_action: () => submit(),
		});

		const redraw = () => {
			rows.forEach((row, i) => (row.idx = i + 1));
			d.fields_dict.rows.grid.refresh();
		};

		async function fill_from_truck() {
			const name = d.get_value("inward_truck");
			if (!name) return;
			const truck = await frappe.db.get_doc("Inward Truck", name);
			truck_rows = truck.items;
			rows.splice(
				0,
				rows.length,
				...truck.items.map((i) => ({ truck_item: i.name, item: i.item, batch_no: i.batch_no, qty: i.boxes }))
			);
			redraw();
			await d.set_value("supplier", truck.supplier);
		}

		const group_of = async (item) => (await frappe.db.get_value("Item", item, "item_group")).message.item_group;

		// Asks the server the same question receiving will ask, so a bay that cannot take a row says so here, in
		// words, before the user presses Receive. Returns the blocking messages (and warnings) found.
		async function check_rows(show) {
			const errors = [];
			const warnings = [];
			const placed = rows.filter((row) => row.item && row.bay && row.qty);
			const codes = placed.length ? await wh.bay_codes(placed.map((row) => row.bay)) : {};
			for (const row of rows) {
				if (!(row.item && row.qty)) {
					row.check = "";
					continue;
				}
				if (!row.bay) {
					row.check = __("Choose a bay");
					continue;
				}
				const issues = await wh.read("stock_api.validate_allocation", {
					bay: codes[row.bay],
					qty: row.qty,
					category: await group_of(row.item),
					item: row.item,
					batch: row.batch_no,
				});
				const bad = issues.filter((i) => i.level === "error");
				const warn = issues.filter((i) => i.level === "warning");
				row.check = bad.length ? `\u2716 ${bad[0].message}` : warn.length ? `\u26A0 ${warn[0].message}` : `\u2714 ${__("OK")}`;
				bad.forEach((i) => errors.push(`${esc(row.item)} in ${esc(codes[row.bay])}: ${esc(i.message)}`));
				warn.forEach((i) => warnings.push(`${esc(row.item)} in ${esc(codes[row.bay])}: ${esc(i.message)}`));
			}
			redraw();
			if (show) {
				if (errors.length) frappe.msgprint({ title: __("Fix these first"), message: errors.join("<br>"), indicator: "red" });
				else frappe.show_alert({ message: warnings.length ? __("Bays are possible, with warnings (see Bay Check).") : __("Every bay can take its row."), indicator: warnings.length ? "orange" : "green" });
			}
			return { errors, warnings };
		}

		async function suggest() {
			const open = rows.filter((row) => row.item && row.qty && !row.bay);
			if (!open.length) return frappe.msgprint(__("Every row with boxes already has a bay."));
			// Free space already promised to earlier rows of this receipt.
			const used = {};
			for (const row of rows) if (row.bay) used[row.bay] = (used[row.bay] || 0) + (Number(row.qty) || 0);
			const unplaced = [];
			const how = [];
			for (const row of open) {
				const found = await wh.read("stock_api.suggest_bays", { category: await group_of(row.item), qty: row.qty, item: row.item });
				// The split is in put-away order (C and D first for a small lot of large tiles); take its first
				// bay that holds the whole row, else any suggested bay that does.
				const fits = (s) => (s.bay.freeBoxes ?? s.free) - (used[s.bay.id] || 0) >= row.qty;
				const planned = found.split.find((s) => s.qty >= row.qty && fits(s));
				if (planned?.placement) how.push(`${esc(row.item)} in ${esc(planned.bay.code)}: ${esc(planned.placement.text)}`);
				const fit = planned || [...found.main, ...found.buffer].find(fits);
				if (!fit) {
					unplaced.push(esc(row.item));
					continue;
				}
				row.bay = fit.bay.id;
				used[fit.bay.id] = (used[fit.bay.id] || 0) + row.qty;
			}
			redraw();
			await check_rows(false);
			if (how.length) frappe.msgprint({ title: __("How to keep them"), message: how.join("<br>") });
			if (unplaced.length) frappe.msgprint(__("No single bay has room for: {0}. Split it over two rows.", [unplaced.join(", ")]));
		}

		// Rows of the same item on the truck are one entry, with one bay line each.
		function entries_of(filled, codes) {
			const entries = new Map();
			for (const row of filled) {
				const on_truck = row.truck_item || truck_rows.find((t) => t.item === row.item)?.name;
				const key = on_truck || `${row.item}|${row.batch_no || ""}`;
				const entry = entries.get(key) || {
					item: row.item,
					truck_item: on_truck,
					shortage_qty: 0,
					damaged_qty: 0,
					lines: [],
				};
				entry.batch_no = entry.batch_no || row.batch_no;
				entry.weight_per_box_kg = entry.weight_per_box_kg || row.weight_per_box_kg || undefined;
				entry.shortage_qty += Number(row.shortage_qty) || 0;
				entry.damaged_qty += Number(row.damaged_qty) || 0;
				if (row.bay && row.qty) entry.lines.push({ bay: codes[row.bay], qty: row.qty });
				entries.set(key, entry);
			}
			return [...entries.values()];
		}

		async function submit() {
			const values = d.get_values();
			if (!values) return;
			const filled = rows.filter((row) => row.item);
			if (filled.some((row) => row.qty && !row.bay)) return frappe.msgprint(__("Choose a bay for every row with boxes."));
			const placed = filled.filter((row) => row.bay && row.qty);
			if (!placed.length) return frappe.msgprint(__("Add at least one bay."));
			const codes = await wh.bay_codes(placed.map((row) => row.bay));
			const { errors, warnings } = await check_rows(false);
			if (errors.length) return frappe.msgprint({ title: __("A bay cannot take its row"), message: errors.join("<br>"), indicator: "red" });
			const send = async () => {
				d.disable_primary_action();
				try {
					const saved = await wh.write("allocation_api.create_allocation", {
						inward_truck: values.inward_truck,
						supplier: values.supplier,
						supplier_invoice_no: values.supplier_invoice_no,
						supplier_invoice_date: values.supplier_invoice_date,
						responsibility: values.responsibility,
						items: entries_of(filled, codes),
					});
					d.hide();
					frappe.show_alert({
						message: __("Stock received: {0}{1}", [
							esc(saved.purchaseReceipt),
							saved.claim ? __(", claim {0} filed", [esc(saved.claim)]) : "",
						]),
						indicator: "green",
					});
					if (on_done) on_done(saved);
					else frappe.set_route("Form", "Bay Allocation", saved.id);
				} finally {
					d.enable_primary_action();
				}
			};
			if (warnings.length) frappe.confirm(`${warnings.join("<br>")}<br><br>${__("Receive anyway?")}`, send);
			else send();
		}

		d.show();
		if (preset.inward_truck) d.set_value("inward_truck", preset.inward_truck);
	};

	// ---- Move stock between bays ------------------------------------------------------------------

	wh.move_stock = (preset = {}, on_done) => {
		let lots = [];
		const label = (lot) => `${lot.itemCode} · ${lot.batchNumber} (${dms_erp.qty_text([{ item: lot.itemCode, qty: lot.boxes }])})`;
		const chosen = () => lots.find((lot) => label(lot) === d.get_value("lot"));
		const d = new frappe.ui.Dialog({
			title: __("Move Stock between Bays"),
			fields: [
				{ fieldname: "from_bay", fieldtype: "Link", options: "Warehouse", label: __("From Bay"), reqd: 1, get_query: bayQuery, onchange: () => load_lots() },
				{ fieldname: "lot", fieldtype: "Select", label: __("Stock to Move"), reqd: 1 },
				{ fieldname: "qty", fieldtype: "Float", label: __("Boxes"), reqd: 1, onchange: () => on_bays_changed() },
				{ fieldname: "to_bay", fieldtype: "Link", options: "Warehouse", label: __("To Bay"), reqd: 1, get_query: bayQuery, onchange: () => on_bays_changed() },
				{ fieldtype: "Column Break" },
				{
					fieldname: "transfer_type",
					fieldtype: "Select",
					label: __("Transfer Type"),
					reqd: 1,
					options: ["Main→Buffer", "Buffer→Main", "Main→Damage", "Damage→Insurance Claim", "Display→Main", "Warehouse→Dealer Display"],
				},
				{
					fieldname: "reason",
					fieldtype: "Select",
					label: __("Reason"),
					reqd: 1,
					options: ["Reallocation", "Damage Identified", "Insurance Claim", "Display Setup", "Consolidation", "Other"],
				},
				{ fieldname: "damage_type", fieldtype: "Select", label: __("Damage Type"), options: "\nBroken\nChipped\nWet\nOther" },
				{ fieldname: "claim_ref", fieldtype: "Data", label: __("Claim Reference") },
				{ fieldname: "remarks", fieldtype: "Small Text", label: __("Remarks") },
			],
			primary_action_label: __("Move"),
			primary_action: async (values) => {
				const lot = chosen();
				if (!lot) return;
				const codes = await wh.bay_codes([values.from_bay, values.to_bay]);
				const saved = await wh.write("transfer_api.transfer_stock", {
					...values,
					lot: undefined,
					from_bay: codes[values.from_bay],
					to_bay: codes[values.to_bay],
					item: lot.itemCode,
					batch_no: lot.batchNumber,
				});
				d.hide();
				frappe.show_alert({ message: __("Moved: {0}", [esc(saved.id)]), indicator: "green" });
				if (on_done) on_done(saved);
			},
		});

		// What kind of move it is follows from the two bays, so the user is not asked to know the names.
		const TYPE_FOR = {
			"main>buffer": "Main→Buffer",
			"buffer>main": "Buffer→Main",
			"main>damage": "Main→Damage",
			"buffer>damage": "Main→Damage",
			"damage>insurance_claim": "Damage→Insurance Claim",
			"display>main": "Display→Main",
			"main>display": "Warehouse→Dealer Display",
		};
		async function on_bays_changed() {
			const from = d.get_value("from_bay");
			const to = d.get_value("to_bay");
			if (!from || !to) return;
			const kinds = await Promise.all([from, to].map((n) => frappe.db.get_value("Warehouse", n, "custom_bay_type").then((r) => r.message.custom_bay_type)));
			const type = TYPE_FOR[`${kinds[0]}>${kinds[1]}`];
			if (type) d.set_value("transfer_type", type);
			if (!d.get_value("reason")) d.set_value("reason", type === "Main→Damage" ? "Damage Identified" : "Reallocation");
			const lot = chosen();
			const qty = d.get_value("qty");
			if (!lot || !qty) return;
			const codes = await wh.bay_codes([to]);
			const issues = await wh.read("stock_api.validate_allocation", {
				bay: codes[to], qty, item: lot.itemCode, batch: lot.batchNumber,
				category: (await frappe.db.get_value("Item", lot.itemCode, "item_group")).message.item_group,
			});
			const bad = issues.filter((i) => i.level === "error");
			const warn = issues.filter((i) => i.level === "warning");
			const text = bad.length ? `<span style="color:var(--red-500)">\u2716 ${esc(bad[0].message)}</span>`
				: warn.length ? `<span style="color:var(--orange-500)">\u26A0 ${esc(warn[0].message)}</span>`
				: `<span style="color:var(--green-600)">\u2714 ${__("This bay can take it.")}</span>`;
			d.set_df_property("to_bay", "description", text);
		}

		async function load_lots() {
			const bay = d.get_value("from_bay");
			lots = bay ? await wh.read("stock_api.list_stock", { bay }) : [];
			d.set_df_property("lot", "options", ["", ...lots.map(label)]);
			d.fields_dict.lot.df.onchange = () => on_bays_changed();
			const wanted = lots.find((l) => l.itemCode === preset.item && l.batchNumber === preset.batch_no);
			if (wanted) d.set_value("lot", label(wanted));
			else if (lots.length === 1) d.set_value("lot", label(lots[0]));
		}

		d.show();
		if (preset.from_bay) d.set_value("from_bay", preset.from_bay);
	};

	// ---- Create a row of bays ---------------------------------------------------------------------

	const MM = { mm: 1, cm: 10, m: 1000, inch: 25.4, ft: 304.8 };

	wh.create_bays = (preset = {}, on_done) => {
		const size = (fieldname, label) => ({ fieldname, fieldtype: "Float", label, reqd: 1 });
		const d = new frappe.ui.Dialog({
			title: __("Create Bays"),
			size: "large",
			fields: [
				{ fieldname: "parent_warehouse", fieldtype: "Link", options: "Warehouse", label: __("Warehouse"), reqd: 1, default: preset.parent_warehouse, get_query: () => ({ filters: { is_group: 1 } }) },
				{ fieldname: "prefix", fieldtype: "Data", label: __("Code Prefix"), reqd: 1, description: __("A gives A-01, A-02…") },
				{ fieldname: "start_at", fieldtype: "Int", label: __("Start at Number"), reqd: 1, default: 1 },
				{ fieldname: "count", fieldtype: "Int", label: __("Number of Bays"), reqd: 1, default: 1 },
				{ fieldname: "bay_type", fieldtype: "Select", label: __("Bay Type"), reqd: 1, default: "main", options: ["main", "buffer", "wall", "damage", "insurance_claim", "display", "blocked"] },
				{ fieldname: "zone", fieldtype: "Data", label: __("Zone"), reqd: 1 },
				{
					fieldname: "placement",
					fieldtype: "Select",
					label: __("Placement"),
					options: "\nstand\nfloor",
					depends_on: "eval:doc.bay_type=='main'",
					description: __("Stand: boxes lean on a stand (needs a height). Floor: boxes are piled on the floor (no height). Empty: by the code's series, C and D are floor bays."),
				},
				{ fieldname: "categories", fieldtype: "MultiSelectList", label: __("Suitable Item Groups"), get_data: (txt) => frappe.db.get_link_options("Item Group", txt) },
				{ fieldtype: "Column Break" },
				{ fieldname: "unit", fieldtype: "Select", label: __("Length, Width and Height in"), options: ["ft", "m", "inch", "cm", "mm"], default: "ft", reqd: 1 },
				size("length", __("Length")),
				size("width", __("Width")),
				{ fieldname: "height", fieldtype: "Float", label: __("Height"), depends_on: "eval:doc.bay_type=='main' && doc.placement!='floor'", mandatory_depends_on: "eval:doc.bay_type=='main' && doc.placement=='stand'", description: __("Not needed for floor and buffer bays.") },
				{ fieldname: "small_unit", fieldtype: "Select", label: __("Slot Gap and Top Clearance in"), options: ["mm", "cm", "inch", "ft", "m"], default: "mm", reqd: 1 },
				{ fieldname: "slot_gap", fieldtype: "Float", label: __("Gap between Slots"), default: 100, depends_on: "eval:doc.bay_type=='main' && doc.placement!='floor'" },
				{ fieldname: "back_margin_boxes", fieldtype: "Int", label: __("Back Margin (boxes)"), default: 4, depends_on: "eval:doc.bay_type=='main' && doc.placement!='floor'" },
				{ fieldname: "front_margin_boxes", fieldtype: "Int", label: __("Front Margin (boxes)"), default: 5, depends_on: "eval:doc.bay_type=='main' && doc.placement!='floor'" },
				{ fieldname: "top_clearance", fieldtype: "Float", label: __("Top Clearance"), default: 15, depends_on: "eval:doc.bay_type=='main' && doc.placement!='floor'" },
			],
			primary_action_label: __("Create"),
			primary_action: async (v) => {
				const mm = (value) => value * MM[v.unit];
				const small_mm = (value) => (value || 0) * MM[v.small_unit];
				// A floor or buffer bay has no stand: only its floor area is sent.
				const floor = v.bay_type === "buffer" || (v.bay_type === "main" && v.placement === "floor");
				const stand = v.bay_type === "main" && !floor;
				const result = await wh.write("bay_api.create_bay_grid", {
					prefix: v.prefix,
					count: v.count,
					start_at: v.start_at,
					bay_type: v.bay_type,
					parent_warehouse: v.parent_warehouse,
					zone: v.zone,
					categories: v.categories || [],
					length_mm: mm(v.length),
					width_mm: mm(v.width),
					placement: v.bay_type === "main" ? v.placement : undefined,
					height_mm: floor ? undefined : v.height ? mm(v.height) : undefined,
					// Sent even when zero: a bay with no gap or margin is a real bay.
					slot_gap_mm: floor ? undefined : small_mm(v.slot_gap),
					back_margin_boxes: floor ? undefined : v.back_margin_boxes || 0,
					front_margin_boxes: floor ? undefined : v.front_margin_boxes || 0,
					top_clearance_mm: floor ? undefined : small_mm(v.top_clearance),
					units: { length: v.unit, width: v.unit, height: v.unit, slotGap: v.small_unit, topClearance: v.small_unit },
				});
				d.hide();
				frappe.show_alert({ message: __("{0} bays created. Codes already in use were skipped.", [result.created]), indicator: "green" });
				if (on_done) on_done(result);
			},
		});
		d.show();
	};

	// ---- Labels -----------------------------------------------------------------------------------

	wh.print_stickers = (allocation, on_done) => {
		frappe.prompt(
			{ fieldname: "copies", fieldtype: "Int", label: __("Copies per Box"), default: 1, reqd: 1 },
			async ({ copies }) => {
				// Opened before the request so the browser does not treat it as an unwanted pop-up.
				const tab = window.open("", "_blank");
				if (!tab) return frappe.msgprint(__("Allow pop-ups to print stickers."));
				try {
					const html = await wh.write("allocation_api.render_box_stickers_html", { allocation, copies_per_box: copies });
					tab.document.write(html);
					tab.document.close();
				} catch (error) {
					tab.close();
					throw error;
				}
				const { message } = await frappe.db.get_value("Bay Allocation", allocation, "status");
				// "Printed" must not pull an already placed slip back a step.
				if (message.status === "Confirmed") await wh.write("allocation_api.mark_allocation_printed", { allocation });
				if (on_done) on_done();
			},
			__("Print Box Stickers"),
			__("Print")
		);
	};
})();
