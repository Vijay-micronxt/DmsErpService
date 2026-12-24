// The staff app's warehouse map in ERP Desk: a card per building, the floor plan (an aisle with the bays of
// one series on each side, as on the client's sketches) or the list of tiles, with the same colours and filters.

frappe.pages["dms-bay-map"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Bay Map"), single_column: true });
	const wh = dms_erp.warehouse;
	const esc = wh.esc;
	let bays = [];
	let lots = [];

	const TYPES = {
		main: "Main", buffer: "Buffer", wall: "Wall", damage: "Damage", insurance_claim: "Insurance Claim", display: "Display", blocked: "Blocked",
	};
	const TYPE_COLOUR = { main: "#4f46e5", buffer: "#f59e0b", wall: "#14b8a6", damage: "#e11d48", insurance_claim: "#8b5cf6", display: "#0ea5e9", blocked: "#64748b" };
	let view = "plan";
	let building = "";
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
	page.add_inner_button(__("List"), () => { view = "list"; draw(); }, __("View"));
	page.add_inner_button(__("Floor plan"), () => { view = "plan"; draw(); }, __("View"));
	page.add_inner_button(__("Receive Stock"), () => wh.receive_stock({}, () => load()));
	page.add_inner_button(__("Move Stock"), () => wh.move_stock({}, () => load()));
	// Making bays is for a System Manager only (the server refuses anyone else).
	if (frappe.user.has_role("System Manager")) {
		page.add_inner_button(__("Create Bays"), () => wh.create_bays({}, () => load()));
		page.add_inner_button(__("Create Wall Bays"), () => {
			frappe.confirm(__("Make a wall bay for every A and B bay that has none?"), async () => {
				const r = await frappe.xcall("dms_erp.warehouse.bay_api.create_wall_bays");
				frappe.show_alert({ message: __("{0} wall bays made.", [r.count]), indicator: "green" });
				load();
			});
		});
	}

	// A wall bay is not a tile of its own: its stock is shown inside the A or B bay it belongs to.
	const lots_in = (bay) => lots.filter((lot) => lot.bayId === bay.id || (bay.wallBay && lot.bayId === bay.wallBay.id));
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

	const NONE = () => __("No warehouse");
	const plain = (code) => String(code || "").replace(/\s+/g, "").toUpperCase();
	// 256/6, 256/7 first, then any other warehouse, then bays with none.
	const rank = (name) => (name === NONE() ? 2 : /^Godown No 256\/[67] Kalkere$/.test(name) ? 0 : 1);
	const by_building = (a, b) => rank(a) - rank(b) || a.localeCompare(b, undefined, { numeric: true });
	const series_of = (code) => (/^([A-Z])\d/.exec(plain(code)) || [])[1];
	const series_text = (list) => {
		const letters = [...new Set(list.map((bay) => series_of(bay.code)).filter(Boolean))].sort();
		return letters.length ? `${letters.join(", ")} ${__("series")}` : "";
	};

	// A buffer bay is a door in the gap before the main bay of its number (B5, B6A, B6). Two buffer bays
	// numbered one after the other (C6A, C7A) sit together before the second number's main bay.
	function place(code, codes) {
		const m = /^([A-Z])(\d+)([A-Z]?)$/.exec(plain(code));
		if (!m) return Number.MAX_SAFE_INTEGER;
		const n = Number(m[2]);
		if (!m[3]) return n;
		return (codes.has(`${m[1]}${n + 1}${m[3]}`) ? n + 0.5 : n - 0.5) + n / 1000;
	}

	// Aisle columns a bay takes, so both sides line up as on the sketches: one, except a lone buffer door
	// (B6A, B10A) which is as wide as two bays across the aisle. A buffer in a pair (C6A, C7A) is one each.
	function span(code, codes) {
		const m = /^([A-Z])(\d+)([A-Z]?)$/.exec(plain(code));
		if (!m || !m[3]) return 1;
		const n = Number(m[2]);
		return codes.has(`${m[1]}${n + 1}${m[3]}`) || codes.has(`${m[1]}${n - 1}${m[3]}`) ? 1 : 2;
	}

	function plan_bay(bay, side, on, columns) {
		const colour = TYPE_COLOUR[bay.type] || "#64748b";
		const pct = Math.min(100, bay.occupancyPct || 0);
		const door = bay.isDoorBay ? `<span style="background:#f59e0b;color:#fff;font-size:8px;font-weight:700;padding:0 3px;border-radius:3px">${__("DOOR")}</span>` : "";
		const wall = bay.wallBay ? ` · ${__("wall")} ${Math.round(bay.wallBay.occupiedBoxes)}/${bay.wallBay.capacityBoxes}` : "";
		const tip = `${bay.code} · ${__(TYPES[bay.type] || bay.type)} · ${pct}% ${__("full")} · ${Math.round(bay.freeBoxes)} ${__("free")}${wall}`;
		return `<div data-bay="${esc(bay.id)}" title="${esc(tip)}" style="width:${columns * 44 + (columns - 1) * 4}px;flex:none;display:flex;flex-direction:${side === "top" ? "column" : "column-reverse"};align-items:center;gap:4px;cursor:pointer;opacity:${on ? 1 : 0.25}">
			<div style="font-size:11px;font-weight:600;text-align:center;line-height:1.1">${esc(bay.code)}<br>${door}</div>
			<div style="width:${columns * 44 + (columns - 1) * 4 - 16}px;height:110px;border:2px solid ${colour};border-radius:3px;background:linear-gradient(to top,${colour2(pct)} ${pct}%,transparent ${pct}%)"></div>
		</div>`;
	}
	const colour2 = (pct) => (pct > 90 ? "#fb7185" : pct > 70 ? "#fbbf24" : "#34d399");

	function plan(list, shown_ids) {
		const by_series = {};
		const other = [];
		for (const bay of list) {
			const letter = series_of(bay.code);
			if (letter) (by_series[letter] ||= []).push(bay);
			else other.push(bay);
		}
		const letters = Object.keys(by_series).sort();
		for (const extra of letters.slice(2)) other.push(...by_series[extra]);
		const row = (letter, side) => {
			const own = by_series[letter] || [];
			const codes = new Set(own.map((bay) => plain(bay.code)));
			own.sort((a, b) => place(a.code, codes) - place(b.code, codes));
			return `<div style="display:flex;gap:4px;align-items:${side === "top" ? "flex-end" : "flex-start"}">
				<div style="width:28px;flex:none;align-self:center;font-weight:700;color:var(--text-muted)">${esc(letter)}</div>
				${own.map((bay) => plan_bay(bay, side, shown_ids.has(bay.id), span(bay.code, codes))).join("")}</div>`;
		};
		return `<div style="overflow-x:auto;border:1px solid var(--border-color);border-radius:8px;padding:12px">
			<div style="width:max-content;min-width:100%">
				${letters[0] ? row(letters[0], "top") : ""}
				<div style="height:2px;background:#94a3b8;margin:6px 0"></div>
				${letters[1] ? row(letters[1], "bottom") : ""}
			</div></div>` +
			(other.length
				? `<p class="small text-muted" style="margin-top:6px">${__("Not on the plan (no series letter and number)")}: ${other.map((bay) => `<a data-bay="${esc(bay.id)}" style="cursor:pointer">${esc(bay.code)}</a>`).join(", ")}</p>`
				: "");
	}

	function building_cards() {
		const names = [...new Set(bays.map((bay) => bay.warehouse || NONE()))].sort(by_building);
		return `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px;margin-bottom:16px">${names
			.map((name) => {
				const own = bays.filter((bay) => (bay.warehouse || NONE()) === name);
				const sized = own.filter((bay) => bay.capacityBoxes > 0);
				const capacity = sized.reduce((t, bay) => t + bay.capacityBoxes, 0);
				const used = sized.reduce((t, bay) => t + bay.occupiedBoxes, 0);
				const pct = capacity ? Math.min(100, Math.round((used / capacity) * 100)) + "%" : "—";
				const empty = own.filter((bay) => !bay.occupiedBoxes).length;
				return `<div class="frappe-card" data-building="${esc(name)}" style="padding:14px;cursor:pointer;display:flex;justify-content:space-between;align-items:center;border:2px solid ${building === name ? "var(--primary)" : "transparent"}">
					<div><div style="font-size:18px;font-weight:600">${esc(name)}</div>
					<div class="small text-muted">${esc([series_text(own), `${own.length} ${__("bays")}`, `${empty} ${__("empty")}`].filter(Boolean).join(" · "))}</div></div>
					<div style="text-align:right"><div style="font-size:20px;font-weight:600">${pct}</div><div class="small text-muted">${__("full")}</div></div></div>`;
			})
			.join("")}</div>`;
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
		for (const bay of bays) (groups[bay.warehouse || NONE()] ||= []).push(bay);
		const names = Object.keys(groups).sort(by_building).filter((name) => !building || name === building);
		const shown_ids = new Set(shown.map((bay) => bay.id));
		const code_order = (a, b) => a.code.localeCompare(b.code, undefined, { numeric: true });
		$body.html(
			building_cards() +
				`<p class="text-muted small">${shown.length} / ${bays.length} ${__("bays")}</p>` +
				names
					.map((name) => {
						const list = groups[name];
						if (view === "plan") {
							return `<h5>${esc(name)} <span class="small text-muted">${esc(series_text(list))} · ${list.length} ${__("bays")}</span></h5>
								<div style="margin-bottom:20px">${plan(list, shown_ids)}</div>`;
						}
						const visible = list.filter((bay) => shown_ids.has(bay.id)).sort(code_order);
						return visible.length
							? `<h5>${esc(name)}</h5>
								<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px;margin-bottom:20px">${visible.map(tile).join("")}</div>`
							: "";
					})
					.join("")
		);
		$body.find("[data-building]").on("click", function () {
			const name = $(this).attr("data-building");
			building = building === name ? "" : name;
			draw();
		});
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
			<div class="small text-muted">${esc(Math.round(bay.freeBoxes * 100) / 100)} ${__("free")}${bay.wallBay ? ` · ${__("Wall")} ${esc(Math.round(bay.wallBay.occupiedBoxes))}/${esc(bay.wallBay.capacityBoxes)}` : ""}</div>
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
		bays = bays.filter((bay) => bay.type !== "wall");
		draw();
	}

	wrapper.reload = load;
};

// Stock moves on other screens, so the map is read again each time it is opened.
frappe.pages["dms-bay-map"].on_page_show = (wrapper) => wrapper.reload && wrapper.reload();
