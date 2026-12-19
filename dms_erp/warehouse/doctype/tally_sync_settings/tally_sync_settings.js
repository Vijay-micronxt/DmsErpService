// Tally Sync Settings: the two Run now buttons, the agent heartbeat warning, and the recent results
// of each direction. The buttons cannot call Tally (the ERP cannot reach it): they leave a request
// the agent on the Tally PC picks up on its next check, about a minute later.

const DIRECTIONS = { import: "Tally to ERP", push: "ERP to Tally" };
const COLOURS = { Success: "green", Failed: "red", "Not placed": "orange", Skipped: "gray" };

// Whether each direction's log is open. The log is collapsed until asked for (it is long and the page has
// more to show above it), and a refresh -- the page reloading, or a run finishing -- keeps it as it was left.
const log_open = {};

function render_log(frm, direction, fieldname) {
	frappe.call({
		method: "dms_erp.warehouse.tally_settings.recent_log",
		args: { direction, limit: 15 },
		callback(r) {
			const rows = r.message || [];
			const esc = frappe.utils.escape_html;
			let html = rows.length
				? `<table class="table table-bordered" style="font-size:12px"><thead><tr><th>When</th><th>Result</th><th>Document</th><th>Tally voucher</th><th>Message</th></tr></thead><tbody>` +
				  rows
						.map(
							(x) =>
								`<tr><td>${frappe.datetime.str_to_user(x.last_tried || "")}</td>` +
								`<td><span class="indicator-pill ${COLOURS[x.status] || "gray"}">${esc(x.status)}</span></td>` +
								`<td>${x.reference_name ? `<a href="/app/${frappe.router.slug(x.reference_doctype || "")}/${encodeURIComponent(x.reference_name)}">${esc(x.reference_doctype || "")} ${esc(x.reference_name)}</a>` : ""}</td>` +
								`<td>${esc(((x.tally_voucher_type || "") + " " + (x.tally_voucher_no || "")).trim())}</td>` +
								`<td>${esc(x.message || "")}${x.attempts > 1 ? ` <i>(tried ${x.attempts} times)</i>` : ""}</td></tr>`
						)
						.join("") +
				  `</tbody></table>`
				: `<p class="text-muted">Nothing logged yet.</p>`;
			html += `<a href="/app/tally-sync-log?direction=${encodeURIComponent(DIRECTIONS[direction])}">Open the full ${DIRECTIONS[direction]} log</a>`;
			const failed = rows.filter((x) => x.status === "Failed").length;
			const summary =
				`<summary style="cursor:pointer;font-weight:600;padding:6px 0;user-select:none">${__("Recent log")} (${rows.length})` +
				(failed ? ` <span class="indicator-pill red" style="margin-left:6px">${failed} ${__("failed")}</span>` : "") +
				`</summary>`;
			const $wrapper = frm.fields_dict[fieldname].$wrapper;
			$wrapper.html(`<details class="tally-log-toggle"${log_open[direction] ? " open" : ""}>${summary}${html}</details>`);
			$wrapper.find("details").on("toggle", function () {
				log_open[direction] = this.open;
			});
		},
	});
}

// ---- live progress: what the agent is doing, refreshed every 2 s while a run is waiting or running
const LIVE_FIELDS = { import: "import_live_html", push: "push_live_html" };
const pollers = {};
const STATE_LABEL = {
	Requested: ["orange", __("Waiting for the agent on the Tally PC to pick it up (within about a minute)")],
	Running: ["blue", __("Running")],
	Finished: ["green", __("Finished")],
};

function live_html(d, direction) {
	const esc = frappe.utils.escape_html;
	if (!d.state) {
		return `<p class="text-muted">${__("No run yet. Press the button at the top to start one.")}</p>`;
	}
	const [colour, label] = STATE_LABEL[d.state] || ["gray", d.state];
	const pct = d.total ? Math.min(100, Math.round((100 * d.done) / d.total)) : d.state === "Finished" ? 100 : 0;
	const bar = d.total
		? `<div class="progress" style="height:8px;margin:6px 0"><div class="progress-bar" style="width:${pct}%"></div></div><div class="text-muted small">${d.done} ${__("of")} ${d.total}</div>`
		: "";
	return (
		`<div><span class="indicator-pill ${colour}">${esc(label)}</span></div>${bar}` +
		`<pre class="tally-live-log" style="max-height:240px;overflow:auto;font-size:12px;background:var(--control-bg);padding:8px;border-radius:6px;margin-top:8px">${esc((d.log || []).join("\n"))}</pre>`
	);
}

function stop_polling(direction) {
	if (pollers[direction]) {
		clearInterval(pollers[direction]);
		delete pollers[direction];
	}
}

function show_progress(frm, direction, keep_polling) {
	frappe.call({
		method: "dms_erp.warehouse.tally_settings.get_progress",
		args: { direction },
		callback(r) {
			const d = r.message || {};
			// left the page, or the form was replaced: stop asking
			if (!cur_frm || cur_frm.doctype !== "Tally Sync Settings" || !frm.fields_dict[LIVE_FIELDS[direction]]) {
				return stop_polling(direction);
			}
			const wrapper = frm.fields_dict[LIVE_FIELDS[direction]].$wrapper;
			wrapper.html(live_html(d, direction));
			const pre = wrapper.find(".tally-live-log")[0];
			if (pre) pre.scrollTop = pre.scrollHeight;
			const active = d.state === "Requested" || d.state === "Running";
			if (active && keep_polling && !pollers[direction]) {
				pollers[direction] = setInterval(() => show_progress(frm, direction, true), 2000);
			}
			if (!active && pollers[direction]) {
				stop_polling(direction);
				render_log(frm, direction, direction === "import" ? "import_log_html" : "push_log_html"); // the finished run is in the log now
			}
		},
	});
}

// "Sync now" first says what it is about to send, and only asks the agent once that is confirmed.
function confirm_push(frm) {
	frappe.call({
		method: "dms_erp.warehouse.tally_settings.push_preview",
		freeze: true,
		callback(r) {
			const p = r.message || {};
			if (!p.total) {
				frappe.msgprint({ title: __("Nothing to send"), message: __("No submitted document is waiting to go to Tally."), indicator: "blue" });
				return;
			}
			const user = (d) => frappe.datetime.str_to_user(d);
			const range = p.fromDate
				? p.toDate
					? __("dated {0} to {1}", [user(p.fromDate), user(p.toDate)])
					: __("dated {0} onwards", [user(p.fromDate)])
				: p.toDate
					? __("dated up to {0}", [user(p.toDate)])
					: __("of any date");
			const rows = p.types
				.map((t) => `<tr><td>${frappe.utils.escape_html(t.type)}</td><td style="text-align:right">${t.count}</td><td>${t.first === t.last ? user(t.first) : user(t.first) + " – " + user(t.last)}</td></tr>`)
				.join("");
			const message =
				`<p><b>${p.total === 1 ? __("1 document") : __("{0} documents", [p.total])} ${p.types.length === 1 ? __("of 1 type") : __("of {0} types", [p.types.length])}</b> ${__("will be sent to Tally")} (${range}).</p>` +
				`<table class="table table-bordered" style="font-size:12px"><thead><tr><th>${__("Document type")}</th><th style="text-align:right">${__("Documents")}</th><th>${__("Dated")}</th></tr></thead><tbody>${rows}</tbody></table>` +
				`<p class="text-muted">${__("Send them?")}</p>`;
			frappe.confirm(message, () => run_now(frm, "push"));
		},
	});
}

function run_now(frm, direction) {
	frappe.call({
		method: "dms_erp.warehouse.tally_settings.request_run",
		args: { direction },
		freeze: true,
		callback() {
			frappe.show_alert({ message: __("Asked the Tally PC to run {0}. It starts within about a minute.", [DIRECTIONS[direction]]), indicator: "green" });
			frm.reload_doc();
		},
	});
}

// Frappe puts the site's time zone ("Asia/Kolkata") under every date-time field unless the field says
// hide_timezone. These fields show the site's own time, which is the one staff expect, so the note is only noise.
// A field's own description is kept; only the zone line is taken out. (A field cannot carry this in its JSON:
// hide_timezone is read from the form control, not stored on the field.)
function hide_timezone_hint(frm, fieldnames) {
	fieldnames.forEach((name) => {
		const control = frm.fields_dict[name];
		if (!control) return;
		control.df.hide_timezone = 1;
		const zone = control.get_user_time_zone ? control.get_user_time_zone() : "";
		const own = (control.df.description || "")
			.split("<br>")
			.filter((part) => part.trim() && part.trim() !== zone)
			.join("<br>");
		control.df.description = own || "";
		control.$wrapper.find(".help-box").html(own ? __(own, null, control.df.parent) : "");
		control._description = control.df.description;
	});
}

// An editable grid shows each cell as plain text until its row is clicked, so the first click on a tick box only
// switched the row into editing and the second click ticked it: two clicks for every box on this page. These two
// tables are nothing but tick boxes, so a click on one ticks or unticks it at once.
function tick_with_one_click(frm) {
	frappe.dom.set_style(
		`[data-fieldname="import_types"] .grid-static-col .static-area input[type=checkbox],
		[data-fieldname="push_types"] .grid-static-col .static-area input[type=checkbox] { pointer-events: none; }
		[data-fieldname="import_types"] .grid-static-col .static-area,
		[data-fieldname="push_types"] .grid-static-col .static-area { cursor: pointer; }`,
		"tally-sync-one-click"
	);
	["import_types", "push_types"].forEach((table) => {
		const field = frm.fields_dict[table];
		if (!field || !field.grid || field.grid.one_click_ticks) return;
		field.grid.one_click_ticks = true;
		// In the capture phase, so it runs before the row's own click handler turns the row into inputs.
		field.grid.wrapper[0].addEventListener(
			"click",
			(event) => {
				const cell = $(event.target).closest(".grid-static-col");
				const row = $(event.target).closest(".grid-row").data("grid_row");
				if (!cell.length || !row || !row.doc || !cell.find(".static-area:visible").length) return;
				const fieldname = cell.attr("data-fieldname");
				const df = field.grid.get_docfield(fieldname);
				if (!df || df.fieldtype !== "Check" || df.read_only) return;
				event.stopPropagation();
				event.preventDefault();
				if (table === "push_types" && fieldname === "enabled" && row.doc.availability === "Not built yet" && !cint(row.doc.enabled)) {
					frappe.show_alert({ message: __("{0} cannot be sent to Tally yet: it is not built.", [row.doc.document_type]), indicator: "orange" });
					return;
				}
				frappe.model.set_value(row.doc.doctype, row.doc.name, fieldname, cint(row.doc[fieldname]) ? 0 : 1);
				row.refresh_field(fieldname);
			},
			true
		);
	});
}

// The sections of each direction; DMS Sales Settings says which directions this site uses.
const DIRECTION_SECTIONS = {
	import: ["import_section", "import_window_section", "import_masters_section", "import_types_section", "import_status_section"],
	push: ["push_section", "push_range_section", "push_types_section", "push_status_section"],
};

function show_directions(frm) {
	const shown = (frm.doc.__onload || {}).shown;
	if (!shown) return;
	Object.entries(DIRECTION_SECTIONS).forEach(([direction, sections]) =>
		sections.forEach((section) => frm.set_df_property(section, "hidden", shown[direction] ? 0 : 1))
	);
}

frappe.ui.form.on("Tally Sync Settings", {
	refresh(frm) {
		show_directions(frm);
		tick_with_one_click(frm);
		hide_timezone_hint(frm, ["agent_last_seen", "import_last_run", "push_last_run"]);
		const stale = !frm.doc.agent_last_seen || moment().diff(moment(frm.doc.agent_last_seen), "minutes") > 5;
		// Connected means the program on the Tally PC has checked in within the last 5 minutes; "Tally last seen"
		// below says exactly when.
		frm.dashboard.clear_headline(); // set_headline_alert adds a banner each time; an old "not connected" must not stay under a new "connected"
		frm.dashboard.set_headline_alert(stale ? __("Tally is not connected.") : __("Tally is connected."), stale ? "red" : "green");
		if (!frm.is_dirty()) {
			if (cint(frm.doc.tally_to_erp_enabled)) {
				frm.add_custom_button(__("Run now"), () => run_now(frm, "import"), __("Tally to ERP"));
			}
			if (cint(frm.doc.erp_to_tally_enabled)) {
				frm.add_custom_button(__("Sync now"), () => confirm_push(frm), __("ERP to Tally"));
			}
		}
		render_log(frm, "import", "import_log_html");
		render_log(frm, "push", "push_log_html");
		show_progress(frm, "import", true);
		show_progress(frm, "push", true);
	},
	tally_to_erp_enabled(frm) {
		if (cint(frm.doc.tally_to_erp_enabled) && !frm.doc.import_from_date) {
			frm.set_value("import_from_date", frappe.datetime.get_today());
			frappe.show_alert({ message: __("Only vouchers dated from today will be pulled. Change the date only if you mean to pull older ones."), indicator: "orange" });
		}
	},
	erp_to_tally_enabled(frm) {
		if (cint(frm.doc.erp_to_tally_enabled) && !frm.doc.push_from_date) {
			frm.set_value("push_from_date", frappe.datetime.get_today());
			frappe.show_alert({ message: __("Only documents dated from today will be sent. Change the date only if you mean to send older ones."), indicator: "orange" });
		}
	},
});
