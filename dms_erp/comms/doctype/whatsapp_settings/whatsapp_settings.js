// WhatsApp Settings: a live status dashboard underneath the two toggles above it --
// what's configured in site_config.json, and what each feature is actually doing
// right now, not just what the checkboxes say. Same split tally_sync_settings.js
// uses (a server call on refresh, rendered into one HTML field's $wrapper).

function pill(ok, label) {
	return `<span class="indicator-pill ${ok ? "green" : "red"}" style="margin-right:8px">${frappe.utils.escape_html(label)}</span>`;
}

function render_status(frm, status) {
	const configured_rows = [
		[status.whats91_configured, __("whats91 auth token")],
		[status.otp_template_configured, __("whats91 OTP template")],
		[status.webhook_secret_configured, __("Inbound webhook secret")],
		[status.webhook_token_configured, __("whats91 webhook header token")],
		[status.llm_configured, status.llm_provider ? __("LLM ({0})", [status.llm_provider]) : __("LLM provider")],
	];

	const core_ready = status.whats91_configured && status.llm_configured;
	const feature_rows = [
		["green", __("Active"), __("Dealer identification"), ""],
		[core_ready ? "green" : "orange", core_ready ? __("Active") : __("Needs config"), __("Dealer-specific item availability"), core_ready ? "" : __("needs whats91 + LLM configured above")],
		[status.price_reply_enabled ? "green" : "gray", status.price_reply_enabled ? __("On") : __("Off"), __("Dealer-specific price"), status.price_reply_enabled ? "" : __("acknowledges only, no price shown")],
		[status.smart_alternatives_enabled ? "green" : "gray", status.smart_alternatives_enabled ? __("On") : __("Off"), __("Catalog-matched alternative suggestions"), status.smart_alternatives_enabled ? __("min {0} matching attributes", [status.smart_alt_min_matches]) : __("only the staff-curated link, if any")],
		[status.credit_heads_up_enabled ? "green" : "gray", status.credit_heads_up_enabled ? __("On") : __("Off"), __("Credit-limit heads-up on WhatsApp orders"), status.credit_heads_up_enabled ? (status.credit_heads_up_show_outstanding_dues ? __("includes outstanding dues") : __("credit limit only")) : __("gate still enforced, just not explained early")],
		[status.category_inquiry_enabled ? "green" : "gray", status.category_inquiry_enabled ? __("On") : __("Off"), __("Clarifying question on a vague product need"), status.category_inquiry_enabled ? "" : __("left unanswered, same as any other unresolved message")],
		[status.reorder_nudge_enabled ? "green" : "gray", status.reorder_nudge_enabled ? __("On") : __("Off"), __("Reorder nudge for a dealer who's overdue"), status.reorder_nudge_enabled ? __("rides along with a normal reply, never cold") : ""],
		[status.lead_time_routing_enabled ? "green" : "gray", status.lead_time_routing_enabled ? __("On") : __("Off"), __("Route straight to an alternative on a known wait"), status.lead_time_routing_enabled ? "" : __("lead time still shown; alternatives still need to be asked for")],
		[status.discount_policy_explanation_enabled ? "green" : "gray", status.discount_policy_explanation_enabled ? __("On") : __("Off"), __("Discount-policy explanation on a discount request"), status.discount_policy_explanation_enabled ? __("never states a number, defers to staff") : ""],
		["gray", __("Planned"), __("Logistics status"), ""],
		["gray", __("Planned"), __("Delivery status"), ""],
	];

	const configured_html = configured_rows.map(([ok, label]) => pill(ok, ok ? __("{0}: configured", [label]) : __("{0}: not configured", [label]))).join("");

	const feature_html = feature_rows
		.map(([colour, state, label, note]) => {
			const note_html = note ? ` <span class="text-muted">(${frappe.utils.escape_html(note)})</span>` : "";
			return `<div style="margin-bottom:4px"><span class="indicator-pill ${colour}" style="margin-right:8px">${frappe.utils.escape_html(state)}</span>${frappe.utils.escape_html(label)}${note_html}</div>`;
		})
		.join("");

	frm.fields_dict.status_html.$wrapper.html(
		`<div><b>${__("Configuration")}</b><div style="margin:6px 0">${configured_html}</div></div>` +
			`<div style="margin-top:12px"><b>${__("Features")}</b><div style="margin-top:6px">${feature_html}</div></div>`
	);
}

frappe.ui.form.on("WhatsApp Settings", {
	refresh(frm) {
		frappe.call({
			method: "dms_erp.comms.whatsapp_settings.get_status",
			callback(r) {
				if (r.message) render_status(frm, r.message);
			},
		});
	},
});
