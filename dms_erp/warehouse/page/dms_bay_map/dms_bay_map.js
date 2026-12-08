// The staff app's bay map in ERP Desk: every bay as a tile, with the same colours and filters.

frappe.pages["dms-bay-map"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Bay Map"), single_column: true });
	const wh = dms_erp.warehouse;
	const esc = wh.esc;
	let bays = [];
	let lots = [];

	const TYPES = {
		main: "Main", buffer: "Buffer", damage: "Damage", insurance_claim: "Insurance Claim", display: "Display", blocked: "Blocked",
	};
	const FILL = ["Any occupancy", "Empty", "Up to 70% full", "71–90% full", "Over 90% full"];

	const search = page.add_field({ fieldname: "search", fieldtype: "Data", label: __("Bay code"), change: () => draw() });
	const stock = page.add_field({ fieldname: "stock", fieldtype: "Data", label: __("Item or batch"), change: () => draw() });
	const type = page.add_field({
		fieldname: "type", fieldtype: "Select", label: __("Bay type"),
		options: [{ value: "", label: __("All bay types") }, ...Object.entries(TYPES).map(([value, label]) => ({ value, label: __(label) }))],
		change: () => draw(),
	});
	const fill = page.add_field({ fieldname: "fill", fieldtype: "Select", label: __("Occupancy"), options: FILL, default: FILL[0], change: () => draw() });

	const $body = $('<div style="padding:12px 0"></div>').appendTo(page.body);

	page.set_primary_action(__("Refresh"), () => load());
	page.add_inner_button(__("Receive Stock"), () => wh.receive_stock({}, () => load()));
	page.add_inner_button(__("Move Stock"), () => wh.move_stock({}, () => load()));
	page.add_inner_button(__("Create Bays"), () => wh.create_bays({}, () => load()));

	const lots_in = (bay) => lots.filter((lot) => lot.bayId === bay.id);
	const contents = (rows) => dms_erp.qty_text(rows.map((lot) => ({ item: lot.itemCode, qty: lot.boxes })));
	const colour = (pct) => (pct > 90 ? "#e11d48" : pct > 70 ? "#f59e0b" : "#10b981");

	function fills(bay, wanted) {
		if (!wanted || wanted === FILL[0]) return true;
		if (wanted === "Empty") return bay.occupiedBoxes === 0;
		// A bay with no capacity has no percentage, so it is in none of the ranges.
		if (!bay.capacityBoxes || !bay.occupiedBoxes) return false;
		const pct = bay.occupancyPct;
		if (wanted === FILL[2]) return pct <= 70;
		if (wanted === FILL[3]) return pct > 70 && pct <= 90;
		return pct > 90;
	}

	function draw() {
		const q = (search.get_value() || "").trim().toLowerCase();
		const s = (stock.get_value() || "").trim().toLowerCase();
		const shown = bays.filter(
			(bay) =>
				(!q || `${bay.code} ${bay.name}`.toLowerCase().includes(q)) &&
				(!s || lots_in(bay).some((l) => `${l.itemCode} ${l.itemName} ${l.batchNumber}`.toLowerCase().includes(s))) &&
				(!type.get_value() || bay.type === type.get_value()) &&
				fills(bay, fill.get_value())
		);
		if (!bays.length) return $body.html(`<p class="text-muted text-center">${__("No bays yet. Use Create Bays.")}</p>`);
		const groups = {};
		for (const bay of shown) (groups[bay.warehouse || __("No warehouse")] ||= []).push(bay);
		$body.html(
			`<p class="text-muted small">${shown.length} / ${bays.length} ${__("bays")}</p>` +
				Object.entries(groups)
					.map(
						([name, list]) => `<h5>${esc(name)}</h5>
						<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px;margin-bottom:20px">
						${list.map(tile).join("")}</div>`
					)
					.join("")
		);
		$body.find("[data-bay]").on("click", function () {
			detail(bays.find((bay) => bay.id === $(this).attr("data-bay")));
		});
	}

	function tile(bay) {
		const rows = lots_in(bay);
		const top = rows.slice(0, 2).map((l) => `${l.itemCode} · ${l.category}`).join(" | ");
		return `<div class="frappe-card" data-bay="${esc(bay.id)}" style="padding:12px;cursor:pointer">
			<div class="flex justify-between"><b>${esc(bay.code)}</b><span class="indicator-pill ${bay.status === "blocked" ? "red" : "gray"}">${esc(__(TYPES[bay.type] || bay.type))}</span></div>
			<div class="small text-muted ellipsis">${esc(top || __("Empty bay"))}</div>
			<div style="height:6px;background:var(--control-bg);border-radius:3px;margin:8px 0">
				<div style="height:6px;border-radius:3px;width:${Math.min(100, bay.occupancyPct)}%;background:${colour(bay.occupancyPct)}"></div></div>
			<div class="small">${esc(contents(rows))} / ${esc(bay.capacityBoxes || 0)} ${__("boxes")} · ${esc(bay.occupancyPct)}%</div>
			<div class="small text-muted">${esc(Math.round(bay.freeBoxes * 100) / 100)} ${__("free")}</div>
		</div>`;
	}

	function detail(bay) {
		const rows = lots_in(bay);
		const d = new frappe.ui.Dialog({
			title: `${bay.code} · ${__(TYPES[bay.type] || bay.type)}`,
			size: "large",
			fields: [{ fieldname: "body", fieldtype: "HTML" }],
			primary_action_label: __("Move Stock"),
			primary_action: () => {
				d.hide();
				wh.move_stock({ from_bay: bay.id }, () => load());
			},
			secondary_action_label: __("Open Bay Record"),
			secondary_action: () => {
				d.hide();
				frappe.set_route("Form", "Warehouse", bay.id);
			},
		});
		const size = [bay.sizeLabel, bay.zone, bay.row].filter(Boolean).join(" · ");
		d.fields_dict.body.$wrapper.html(
			`<p class="text-muted">${esc(size)}</p>
			<p>${esc(contents(rows))} / ${esc(bay.capacityBoxes || 0)} ${__("boxes")} · ${esc(bay.occupancyPct)}%</p>` +
				(rows.length
					? `<table class="table table-bordered"><tr><th>${__("Item")}</th><th>${__("Batch")}</th><th>${__("Quantity")}</th><th>${__("Since")}</th></tr>${rows
							.map(
								(l) => `<tr><td><a href="/app/item/${encodeURIComponent(l.itemCode)}">${esc(l.itemCode)}</a><div class="small text-muted">${esc(l.itemName)}</div></td>
								<td>${esc(l.batchNumber)}</td><td>${esc(contents([l]))}</td><td>${esc(frappe.datetime.str_to_user(l.storedAt))}</td></tr>`
							)
							.join("")}</table>`
					: `<p class="text-muted">${__("Empty bay")}</p>`)
		);
		d.show();
	}

	async function load() {
		$body.html(`<p class="text-muted text-center">${__("Loading…")}</p>`);
		[bays, lots] = await Promise.all([wh.all_bays(), wh.read("stock_api.list_stock")]);
		draw();
	}

	wrapper.reload = load;
};

// Stock moves on other screens, so the map is read again each time it is opened.
frappe.pages["dms-bay-map"].on_page_show = (wrapper) => wrapper.reload && wrapper.reload();
