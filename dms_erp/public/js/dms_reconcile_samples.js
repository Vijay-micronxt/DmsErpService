// Reconcile one dealer's samples in Desk: every sample on display, answered in one save. The same screen as the
// staff app's "Reconcile dealer samples", on the Customer form and on the Sample Display Reconciliation list,
// so nobody has to open each Display Placement Slip. Each row is still its own reconciliation record.

(() => {
	window.dms_erp = window.dms_erp || {};
	if (dms_erp.reconcile_dealer_samples) return;

	// Plain words for the stored values, which stay as they are for the server and the dealer's own replies.
	const RESPONSES = [
		["Still Displayed", "On display"],
		["Removed", "Taken down"],
		["Loose Not Shown", "Not displayed"],
	];
	const ACTIONS = [
		["Keep", "Leave it"],
		["Put-up Replacement", "New design"],
		["Pullback", "Take back"],
	];
	const DEFAULT_ACTION = { "Still Displayed": "Keep", Removed: "Pullback", "Loose Not Shown": "Pullback" };
	const word = (pairs, value) => (pairs.find((p) => p[0] === value) || [value, value])[1];
	const esc = frappe.utils.escape_html;
	const options = (pairs, selected) =>
		pairs.map(([v, l]) => `<option value="${v}"${v === selected ? " selected" : ""}>${__(l)}</option>`).join("");

	dms_erp.reconcile_dealer_samples = (dealer, on_saved) => {
		const dialog = new frappe.ui.Dialog({
			title: __("Reconcile dealer samples"),
			size: "extra-large",
			fields: [
				{ fieldname: "dealer", fieldtype: "Link", options: "Customer", label: __("Dealer"), reqd: 1, default: dealer, onchange: () => load() },
				{ fieldname: "list", fieldtype: "HTML" },
			],
			primary_action_label: __("Save"),
			primary_action: () => save(),
		});
		const $list = () => dialog.fields_dict.list.$wrapper;
		const set_save = (count) => {
			dialog.get_primary_btn().prop("disabled", !count).text(count ? __("Save {0} answers", [count]) : __("Save"));
		};
		const chosen = () => $list().find("tr[data-slip]").filter((_, tr) => $(tr).find(".dms-include").is(":checked"));
		const refresh_auto = ($tr) => {
			const response = $tr.find(".dms-response").val();
			$tr.find(".dms-action option[value='']").text(`${__("Auto")}: ${__(word(ACTIONS, DEFAULT_ACTION[response]))}`);
		};

		async function load() {
			const dealer = dialog.get_value("dealer");
			if (!dealer) return $list().empty(), set_save(0);
			$list().html(`<p class="text-muted">${__("Loading samples…")}</p>`);
			let rows;
			try {
				rows = await frappe.xcall("dms_erp.catalog.sample_api.list_dealer_displays", { dealer });
			} catch (e) {
				return $list().html(`<p class="text-danger">${__("Couldn't load the samples.")}</p>`), set_save(0);
			}
			if (!rows.length) return $list().html(`<p class="text-muted">${__("This dealer has no samples on display.")}</p>`), set_save(0);
			$list().html(`
				<p class="text-muted small">${__("Each sample is saved as its own answer, so it keeps its own history. Untick a row to leave it out.")}</p>
				<table class="table table-bordered"><thead><tr>
					<th></th><th>${__("Sample")}</th><th>${__("Last answer")}</th><th>${__("What happened")}</th><th>${__("Next step")}</th>
				</tr></thead><tbody>${rows
					.map(
						(r) => `<tr data-slip="${esc(r.placement)}">
							<td><input type="checkbox" class="dms-include" checked></td>
							<td>${esc(r.itemName)}<br><span class="text-muted small">${esc(r.item)} · ${__("placed")} ${esc(String(r.placementDate))}</span></td>
							<td>${r.lastResponse ? `${__(word(RESPONSES, r.lastResponse))}<br><span class="text-muted small">${esc(String(r.lastResponseDate))}</span>` : "—"}</td>
							<td><select class="form-control input-sm dms-response">${options(RESPONSES, "Still Displayed")}</select></td>
							<td><select class="form-control input-sm dms-action"><option value="">${__("Auto")}</option>${options(ACTIONS)}</select></td>
						</tr>`,
					)
					.join("")}</tbody></table>`);
			$list().find("tr[data-slip]").each((_, tr) => refresh_auto($(tr)));
			$list().find(".dms-response").on("change", (e) => refresh_auto($(e.target).closest("tr")));
			$list().find(".dms-include").on("change", () => set_save(chosen().length));
			set_save(rows.length);
		}

		async function save() {
			const entries = chosen()
				.map((_, tr) => ({
					placementSlip: $(tr).data("slip"),
					response: $(tr).find(".dms-response").val(),
					action: $(tr).find(".dms-action").val() || null,
				}))
				.get();
			await frappe.xcall("dms_erp.catalog.sample_api.record_reconciliations_bulk", { dealer: dialog.get_value("dealer"), entries: entries });
			frappe.show_alert({ message: __("{0} answers saved", [entries.length]), indicator: "green" });
			dialog.hide();
			if (on_saved) on_saved();
		}

		dialog.show();
		set_save(0);
		if (dealer) load();
	};

	frappe.ui.form.on("Customer", {
		refresh(frm) {
			if (frm.is_new()) return;
			frm.add_custom_button(__("Reconcile Samples"), () => dms_erp.reconcile_dealer_samples(frm.doc.name), __("Actions"));
		},
	});

	frappe.listview_settings["Sample Display Reconciliation"] = Object.assign(frappe.listview_settings["Sample Display Reconciliation"] || {}, {
		onload(listview) {
			listview.page.add_inner_button(__("Reconcile Dealer Samples"), () => dms_erp.reconcile_dealer_samples(null, () => listview.refresh()));
		},
	});
})();
