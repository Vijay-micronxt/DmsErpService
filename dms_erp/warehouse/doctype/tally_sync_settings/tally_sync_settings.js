// Tally Sync Settings: the two Run now buttons, the agent heartbeat warning, and the recent results
// of each direction. The buttons cannot call Tally (the ERP cannot reach it): they leave a request
// the agent on the Tally PC picks up on its next check, about a minute later.

const DIRECTIONS = { import: "Tally to ERP", push: "ERP to Tally" };
const COLOURS = { Success: "green", Failed: "red", "Not placed": "orange", Skipped: "gray" };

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
			frm.fields_dict[fieldname].$wrapper.html(html);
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

frappe.ui.form.on("Tally Sync Settings", {
	refresh(frm) {
		const stale = !frm.doc.agent_last_seen || moment().diff(moment(frm.doc.agent_last_seen), "minutes") > 5;
		if (stale) {
			frm.dashboard.set_headline_alert(
				frm.doc.agent_last_seen
					? __("The Tally PC program last checked in {0}. Nothing will move until it runs again.", [frappe.datetime.comment_when(frm.doc.agent_last_seen)])
					: __("The Tally PC program has never checked in. Start it on the Tally PC (agent.py --service)."),
				"red"
			);
		} else {
			frm.dashboard.set_headline_alert(__("The Tally PC program is running (last checked in {0}).", [frappe.datetime.comment_when(frm.doc.agent_last_seen)]), "green");
		}
		if (!frm.is_dirty()) {
			if (cint(frm.doc.tally_to_erp_enabled)) {
				frm.add_custom_button(__("Run now"), () => run_now(frm, "import"), __("Tally to ERP"));
			}
			if (cint(frm.doc.erp_to_tally_enabled)) {
				frm.add_custom_button(__("Sync now"), () => run_now(frm, "push"), __("ERP to Tally"));
			}
		}
		render_log(frm, "import", "import_log_html");
		render_log(frm, "push", "push_log_html");
		show_progress(frm, "import", true);
		show_progress(frm, "push", true);
	},
	erp_to_tally_enabled(frm) {
		if (cint(frm.doc.erp_to_tally_enabled) && !frm.doc.push_from_date) {
			frm.set_value("push_from_date", frappe.datetime.get_today());
			frappe.show_alert({ message: __("Only documents dated from today will be sent. Change the date only if you mean to send older ones."), indicator: "orange" });
		}
	},
});
