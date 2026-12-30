"""Approval Request (BRD C.11) -- a generic queue/ledger for the six audit-locked
override triggers, rather than Frappe's native Workflow doctype: each trigger needs
a computed business gate (credit-limit math, price comparisons, channel
auto-classification) that's simpler to express as a Python guard than as a
declarative Workflow transition condition. One doctype, three whitelisted
endpoints, and a small per-trigger-type "applier" registry -- wiring up trigger #N
later means adding one entry to APPLIERS and one call site, not a new doctype or a
new set of endpoints.

Only `DMS Management`/`System Manager` may decide (approve/reject) a request --
the same "authorized user" bar BRD C.11 sets for every one of the six triggers.
Raising a request has no role gate of its own: each trigger's own call site (e.g.
sales.order_channel.gate_channel_override, called from quotation_api.create_quotation
and order_api.create_order) already gates who can attempt the underlying action in
the first place.

Wired so far: trigger #6 (Channel Override), trigger #5 (Amend Or Cancel
Submitted Document), trigger #4 (Discount Over Price List), and trigger #1
(Credit Limit Exceeded, sales.credit_limit.gate_credit_limit -- an already
real, existing signal: `Customer Credit Limit` vs a dealer's cumulative
submitted Sales Order value, the same one dashboard.api's own credit-exposure
alert already computes).

Trigger #3 (Pricing Override) is deliberately NOT separately wired -- in this
codebase's data model there's no transaction-level pricing lever apart from
the same per-line `discount_percentage` #4 already gates (BRD C.7.3's "any
transaction-level price or discount change" collapses to one field here); a
real #3 would need a genuine explicit-rate-override capability this API
doesn't have.

Trigger #2 (Overdue Outstanding) is also NOT wired -- unlike #3, this isn't a
missing field but a missing *subsystem*: "overdue" requires knowing which
invoices are past due and unpaid, and this app posts no Sales Invoice or
Payment Entry at all (see dashboard.api's own `outstandingReceivables: 0`
honesty). Building a real #2 means building AR tracking first, well beyond a
gate on an existing action.

See docs/BRD.md C.11 and this module's README for more.
"""

import json

import frappe
from frappe import _
from frappe.utils import now_datetime

from dms_erp.pagination import clamp

DECIDE_ROLES = {"DMS Management", "System Manager"}


def _assert_can_decide():
	if not set(frappe.get_roles(frappe.session.user)) & DECIDE_ROLES:
		frappe.throw(_("Only Management can decide approval requests."), frappe.PermissionError)


def _users_with_any_role(roles: set[str]) -> list[str]:
	rows = frappe.get_all(
		"Has Role",
		filters={"role": ["in", list(roles)], "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	if not rows:
		return []
	return frappe.get_all("User", filters={"name": ["in", rows], "enabled": 1}, pluck="name")


def _notify_pending(doc):
	"""BRD C.11 -- "owner notified even when a delegate acts": every Management/System
	Manager user is notified a request is waiting, not just whichever one happens to
	open the queue first, so a decision never lands with only one delegate ever having
	known about it."""
	subject = _("{0} needs your approval: {1}").format(doc.trigger_type, doc.reason)
	for user in _users_with_any_role(DECIDE_ROLES):
		if user == doc.requested_by:
			continue
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": "Approval Request",
				"document_name": doc.name,
				"subject": subject,
			}
		).insert(ignore_permissions=True)


def _notify_decision(doc):
	"""The other half of "owner notified even when a delegate acts": the original
	requester (the action's own owner) always hears the outcome, regardless of which
	specific Management user -- a delegate, not necessarily the requester's own usual
	approver -- actually made the call."""
	if not doc.requested_by:
		return
	subject = _("Your {0} request was {1}").format(doc.trigger_type, doc.status.lower())
	frappe.get_doc(
		{
			"doctype": "Notification Log",
			"for_user": doc.requested_by,
			"type": "Alert",
			"document_type": "Approval Request",
			"document_name": doc.name,
			"subject": subject,
			"from_user": doc.decided_by,
		}
	).insert(ignore_permissions=True)


def _party_name(doc, payload: dict) -> str | None:
	"""Whose request this is, in words. `requested_by` is often a dealer portal login
	(dealer-<hash>@...), which told Management nothing about the dealer. Read off the document
	being changed, or, for one not created yet, off the payload that will create it."""
	if doc.reference_doctype in ("Sales Order", "Quotation") and doc.reference_name:
		name = frappe.db.get_value(doc.reference_doctype, doc.reference_name, "customer_name")
		if name:
			return name
	if payload.get("dealer"):
		return frappe.db.get_value("Customer", payload["dealer"], "customer_name") or payload["dealer"]
	if payload.get("quotation"):
		return frappe.db.get_value("Quotation", payload["quotation"], "customer_name")
	return None


def _serialize(doc) -> dict:
	payload = json.loads(doc.payload or "{}")
	return {
		"id": doc.name,
		"triggerType": doc.trigger_type,
		"status": doc.status,
		"referenceDoctype": doc.reference_doctype,
		"referenceName": doc.reference_name,
		"requestedBy": doc.requested_by,
		"requestedByName": frappe.db.get_value("User", doc.requested_by, "full_name") or doc.requested_by,
		"partyName": _party_name(doc, payload),
		"requestedAt": doc.requested_at,
		"reason": doc.reason,
		"payload": payload,
		"decidedBy": doc.decided_by,
		"decidedAt": doc.decided_at,
		"decisionNote": doc.decision_note,
	}


def raise_approval_request(
	trigger_type: str,
	reason: str,
	payload: dict,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	status: str = "Pending",
	decided_by: str | None = None,
	decided_at=None,
	decision_note: str | None = None,
) -> dict:
	"""Called from a trigger's own call site -- never whitelisted directly, since
	there's no legitimate reason for a client to raise one out of band from the
	action that needs it. `status`/`decided_*` let an already-authorized requester's
	own action be logged as auto-approved (still an audit trail entry, just no
	queue wait) instead of always landing Pending."""
	doc = frappe.get_doc(
		{
			"doctype": "Approval Request",
			"trigger_type": trigger_type,
			"status": status,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"requested_by": frappe.session.user,
			"requested_at": now_datetime(),
			"reason": reason,
			"payload": json.dumps(payload, default=str),
			"decided_by": decided_by,
			"decided_at": decided_at,
			"decision_note": decision_note,
		}
	)
	doc.flags.dms_raised = True
	doc.insert(ignore_permissions=True)
	if doc.status == "Pending":
		_notify_pending(doc)
	return _serialize(doc)


@frappe.whitelist(methods=["GET"])
def list_pending_approvals(
	trigger_type: str | None = None, status: str = "Pending", limit: int = 20, offset: int = 0
):
	_assert_can_decide()
	limit, offset = clamp(limit, offset)
	filters = {}
	if status:
		filters["status"] = status
	if trigger_type:
		filters["trigger_type"] = trigger_type
	total = frappe.db.count("Approval Request", filters=filters)
	names = frappe.get_all(
		"Approval Request",
		filters=filters,
		pluck="name",
		order_by="requested_at desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return {
		"items": [_serialize(frappe.get_doc("Approval Request", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_approval(name: str):
	_assert_can_decide()
	return _serialize(frappe.get_doc("Approval Request", name))


@frappe.whitelist(methods=["GET"])
def preview_approval(name: str):
	"""BRD C.11 -- amend/cancel "routes for approval with a version diff". Before vs after
	for a still-Pending amend/cancel request, computed from the live document without
	changing it. None for other triggers or decided requests: once decided, the document
	has already moved on and a "before" from today would be wrong."""
	_assert_can_decide()
	doc = frappe.get_doc("Approval Request", name)
	if doc.trigger_type == "Bay Size Change" and doc.status == "Pending":
		return _bay_size_preview(doc)
	if doc.trigger_type != "Amend Or Cancel Submitted Document" or doc.status != "Pending":
		return None
	payload = dict(json.loads(doc.payload or "{}"))
	action = payload.pop("action", None)

	from dms_erp.document_api import APPROVAL_ACTIONS, preview

	if action in APPROVAL_ACTIONS:
		return preview(action, doc.reference_doctype, doc.reference_name)
	if doc.reference_doctype == "Quotation":
		from dms_erp.sales.quotation_api import preview_amend

		return {"kind": "quotation", **preview_amend(action, **payload)}
	if doc.reference_doctype == "Sales Order" and action == "cancel":
		so = frappe.get_doc("Sales Order", payload["order"])
		lines = [
			{"item": row.item_code, "itemName": row.item_name, "qty": row.qty, "rate": row.rate, "amount": row.amount}
			for row in so.items
		]
		return {
			"kind": "cancel",
			"beforeStage": so.get("custom_fulfillment_stage"),
			"afterStage": "Cancelled",
			"before": lines,
			"after": lines,
			"beforeNetTotal": so.net_total,
			"afterNetTotal": so.net_total,
			"error": None,
		}
	return None


@frappe.whitelist(methods=["POST"])
def decide_approval(name: str, decision: str, note: str | None = None):
	_assert_can_decide()
	if decision not in ("Approved", "Rejected"):
		frappe.throw(_("Decision must be Approved or Rejected."), frappe.ValidationError)

	doc = frappe.get_doc("Approval Request", name)
	if doc.status != "Pending":
		frappe.throw(_("This request has already been decided."), frappe.ValidationError)
	# Whoever asked cannot also answer, even holding Management too (a role added after the request, or
	# one person wearing both hats): the approval exists so a second person sees the discount or cancel.
	if doc.requested_by and doc.requested_by == frappe.session.user:
		frappe.throw(_("You can't decide a request you raised yourself. Another Management user must."), frappe.PermissionError)

	doc.status = decision
	doc.decided_by = frappe.session.user
	doc.decided_at = now_datetime()
	doc.decision_note = note
	doc.flags.dms_deciding = True
	doc.save(ignore_permissions=True)
	_notify_decision(doc)

	if decision == "Approved":
		applier = APPLIERS.get(doc.trigger_type)
		if applier:
			result = applier(doc)
			if result:
				doc.reference_doctype = result["doctype"]
				doc.reference_name = result["name"]
				doc.save(ignore_permissions=True)

	return _serialize(doc)


def _refuse_if_already_pending(trigger_type: str, reference_doctype: str, reference_name: str, payload: dict):
	"""One Pending request per document, action and line. Without this every press of Cancel
	queued another identical request, and Management saw a list of repeats (reported from the
	dealer portal). A second, different quantity for the same line is refused too: two pending
	versions of one line would apply in whatever order they happened to be approved.

	Both reads lock, so two presses arriving together can't each find nothing pending."""
	frappe.db.get_value(reference_doctype, reference_name, "name", for_update=True)
	pending = frappe.db.sql(
		"""select payload from `tabApproval Request`
		where status = 'Pending' and trigger_type = %s and reference_doctype = %s and reference_name = %s
		for update""",
		(trigger_type, reference_doctype, reference_name),
		pluck=True,
	)
	target = (payload.get("action"), payload.get("item"))
	for raw in pending:
		other = json.loads(raw or "{}")
		if (other.get("action"), other.get("item")) != target:
			continue
		# Shown to dealers as well as staff: names only their own document.
		if payload.get("action") in ("cancel", "cancel_document"):
			message = _("A request to cancel {0} is already waiting for approval.")
		else:
			message = _("This change to {0} is already waiting for approval.")
		frappe.throw(message.format(reference_name), frappe.ValidationError)


def gate_authorized_action(
	*,
	trigger_type: str,
	reference_doctype: str,
	reference_name: str,
	reason: str,
	action_fn,
	action_kwargs: dict,
	authorized_roles: set[str] | None = None,
	applier_action: str | None = None,
) -> dict:
	"""Shared gate for a BRD C.11 trigger that acts on an *already-existing*
	document -- amend/cancel (#5) today; credit-limit/overdue (#1-#2) can reuse
	this once they're wired, since they're all "is this caller authorized to do
	this to a document that already exists" checks. Discount Over Price List
	(#4) and Channel Override (#6) instead gate a document's own *creation* --
	see gate_document_creation below -- since neither has a reference_name yet
	at gate time.

	`authorized_roles` defaults to DECIDE_ROLES -- the same bar every one of the
	six triggers sets. A caller outside it gets `action_fn` queued as a Pending
	Approval Request instead of run; `action_fn(**action_kwargs)` never executes
	until Management approves it (see APPLIERS).

	`applier_action` is a discriminator stored alongside `action_kwargs` in the
	persisted payload (never passed to `action_fn` itself) -- for a trigger_type
	whose applier has to choose between several possible actions on the same
	reference_doctype (e.g. Quotation's add/remove/update-qty), this is how it
	knows which one to replay. Leave it unset when reference_doctype alone
	already disambiguates the action (one action per doctype)."""
	roles = authorized_roles or DECIDE_ROLES
	payload = dict(action_kwargs)
	if applier_action is not None:
		payload["action"] = applier_action

	if set(frappe.get_roles(frappe.session.user)) & roles:
		result = action_fn(**action_kwargs)
		raise_approval_request(
			trigger_type=trigger_type,
			reason=reason,
			payload=payload,
			reference_doctype=reference_doctype,
			# The action may itself replace the document (Quotation's amend cycle
			# names the new copy differently from `reference_name` above, which is
			# only ever the pre-action name) -- result["id"] is the one that's
			# actually live afterwards, so that's what the audit trail should point at.
			reference_name=result.get("id", reference_name),
			status="Approved",
			decided_by=frappe.session.user,
			decided_at=now_datetime(),
			decision_note="Auto-approved: raised by an already-authorized user.",
		)
		return result

	_refuse_if_already_pending(trigger_type, reference_doctype, reference_name, payload)
	approval = raise_approval_request(
		trigger_type=trigger_type,
		reason=reason + " Needs Management approval before this takes effect.",
		payload=payload,
		reference_doctype=reference_doctype,
		reference_name=reference_name,
	)
	return {"approvalRequired": True, "approval": approval}


def gate_document_creation(
	*,
	trigger_type: str,
	reference_doctype: str,
	reason: str,
	create_fn,
	create_kwargs: dict,
	authorized_roles: set[str] | None = None,
	applier_action: str | None = None,
) -> dict:
	"""Shared gate for a BRD C.11 trigger that gates a document's own *creation*
	-- discount-over-price-list (#4) and credit-limit exceedance (#1) today,
	alongside channel override (#6, sales.order_channel.gate_channel_override,
	kept as its own function since it also has to compare the requested channel
	against auto_classify_channel's default before deciding whether this gate
	even applies). Unlike gate_authorized_action, there's no reference_name yet
	at gate time -- the document doesn't exist until `create_fn` actually runs.

	`authorized_roles` defaults to DECIDE_ROLES -- the same bar every one of the
	six triggers sets. A caller outside it gets `create_fn` queued as a Pending
	Approval Request instead of run; `create_fn(**create_kwargs)` never executes
	until Management approves it (see APPLIERS).

	`applier_action` is a discriminator stored alongside `create_kwargs` in the
	persisted payload (never passed to `create_fn` itself) -- for a trigger_type
	whose applier has to choose between several possible creation paths that
	all produce the same `reference_doctype` (credit-limit exceedance can come
	from either a direct order or a Quotation conversion, both "Sales Order"),
	this is how it knows which one to replay. Leave it unset when
	reference_doctype alone already disambiguates (Channel Override, Discount
	Over Price List: exactly one creation function per doctype)."""
	roles = authorized_roles or DECIDE_ROLES
	payload = dict(create_kwargs)
	if applier_action is not None:
		payload["action"] = applier_action

	if set(frappe.get_roles(frappe.session.user)) & roles:
		result = create_fn(**create_kwargs)
		raise_approval_request(
			trigger_type=trigger_type,
			reason=reason,
			payload=payload,
			reference_doctype=reference_doctype,
			reference_name=result["id"],
			status="Approved",
			decided_by=frappe.session.user,
			decided_at=now_datetime(),
			decision_note="Auto-approved: raised by an already-authorized user.",
		)
		return result

	approval = raise_approval_request(
		trigger_type=trigger_type,
		reason=reason + " Needs Management approval before the document is created.",
		payload=payload,
		reference_doctype=reference_doctype,
	)
	return {"approvalRequired": True, "approval": approval}


DEFAULT_DISCOUNT_APPROVAL_THRESHOLD_PCT = 0


def _discount_approval_threshold_pct() -> float:
	"""BRD C.7.3's own rule for Pacific is "even a one-rupee change" -- no
	threshold, hence the 0 default (same "get_single_value(...) or DEFAULT"
	pattern pricing.dealer_classification._classification_window_days already
	uses for its own BRD-left-open config knob). This app is white-labeled,
	though, so a different client's own business rule may be looser -- e.g.
	discounts up to 5% auto-apply, only above that needs Management approval.
	`DMS Sales Settings.discount_approval_threshold_pct` is that per-site knob;
	changing a client's threshold is a config change, not a code change."""
	return frappe.db.get_single_value("DMS Sales Settings", "discount_approval_threshold_pct") or DEFAULT_DISCOUNT_APPROVAL_THRESHOLD_PCT


def gate_discount_over_price_list(
	*, reference_doctype: str, lines: list[dict], create_fn, create_kwargs: dict
) -> dict:
	"""BRD C.11 trigger #4 / C.7.3: a transaction-level price or discount
	change is an override requiring approval once it's above
	`_discount_approval_threshold_pct()` -- 0 by default (Pacific's own rule is
	"even a one-rupee change", i.e. no threshold at all), but configurable per
	site for a different client. `discount_percentage` (0-100, set per line at
	create_quotation/create_order time) is this codebase's only
	transaction-level pricing lever, so any line above the threshold is the
	whole detection point -- a caller with no line over it never touches the
	approval queue at all.

	(Trigger #3, "any pricing override," is deliberately not wired separately --
	see approvals.api's own module docstring for why it collapses into this
	same check here.)"""
	threshold = _discount_approval_threshold_pct()
	discounted_items = [
		line["item"] for line in lines if float(line.get("discount_percentage") or 0) > threshold
	]
	# BRD C.11 trigger #3 -- staff typed the final rate themselves instead of a discount.
	# Any typed rate is an override (BRD C.7.3: "even a one-rupee change"); callers send
	# `rate` only when it differs from the dealer's price.
	rated_items = [f"{line['item']} at {float(line['rate']):g}" for line in lines if line.get("rate") not in (None, "")]
	if not discounted_items and not rated_items:
		return create_fn(**create_kwargs)

	parts = []
	if rated_items:
		parts.append(f"typed the rate for {', '.join(rated_items)}")
	if discounted_items:
		parts.append(f"applied a discount on {', '.join(discounted_items)} (over the {threshold:.0f}% approval threshold)")
	return gate_document_creation(
		trigger_type="Pricing Override" if rated_items else "Discount Over Price List",
		reference_doctype=reference_doctype,
		reason=f"{frappe.session.user} {' and '.join(parts)}.",
		create_fn=create_fn,
		create_kwargs=create_kwargs,
	)


def _apply_document_creation(doc) -> dict:
	"""Replays the original creation call now that Management has approved it --
	`doc.reference_doctype` was set at raise time (both gate_document_creation and
	gate_channel_override always know which doctype they're gating before the
	document exists), so no dispatch table keyed on trigger_type+doctype is
	needed beyond this if/elif. Shared by every trigger that gates a creation
	(Channel Override, Discount Over Price List)."""
	payload = json.loads(doc.payload or "{}")
	if doc.reference_doctype == "Quotation" and payload.get("action") == "submit_draft":
		from dms_erp.sales.quotation_api import _submit_draft as create_fn

		payload.pop("action")
	elif doc.reference_doctype == "Quotation":
		from dms_erp.sales.quotation_api import _create_quotation as create_fn
	elif doc.reference_doctype == "Sales Order":
		from dms_erp.sales.order_api import _create_order as create_fn
	else:
		frappe.throw(_("Unknown reference doctype for {0}: {1}").format(doc.trigger_type, doc.reference_doctype))
	result = create_fn(**payload)
	return {"doctype": doc.reference_doctype, "name": result["id"]}


def _apply_amend_or_cancel(doc) -> dict:
	"""Replays the original amend/cancel call now that Management has approved
	it. `doc.reference_doctype`/`reference_name` were both already known at raise
	time (unlike Channel Override, this trigger always acts on a document that
	already exists), so the payload only needs to say *which* action on that
	document -- `payload["action"]` -- plus that action's own kwargs."""
	payload = dict(json.loads(doc.payload or "{}"))
	action = payload.pop("action", None)

	from dms_erp.document_api import APPROVAL_ACTIONS

	if action in APPROVAL_ACTIONS:
		action_fn = APPROVAL_ACTIONS[action]
	elif doc.reference_doctype == "Quotation":
		from dms_erp.sales.quotation_api import AMEND_ACTIONS

		action_fn = AMEND_ACTIONS.get(action)
	elif doc.reference_doctype == "Sales Order":
		from dms_erp.sales.order_api import _cancel_order_action

		action_fn = _cancel_order_action if action == "cancel" else None
	else:
		action_fn = None

	if action_fn is None:
		frappe.throw(
			_("Unknown amend/cancel action {0} for {1}.").format(action, doc.reference_doctype),
			frappe.ValidationError,
		)

	result = action_fn(**payload)
	return {"doctype": doc.reference_doctype, "name": result["id"]}


def _apply_credit_limit_exceeded(doc) -> dict:
	"""Replays the original order-creating call now that Management has
	approved it. Unlike Channel Override/Discount Over Price List (exactly one
	creation function per reference_doctype), this trigger's `reference_doctype`
	is always "Sales Order" whether the order came from order_api.create_order
	(direct/Inquiry-sourced) or quotation_api.convert_to_order (a Quotation
	conversion) -- `payload["action"]` (set via gate_credit_limit's
	`applier_action`) says which one to replay."""
	payload = dict(json.loads(doc.payload or "{}"))
	action = payload.pop("action", None)

	if action == "create_order":
		from dms_erp.sales.order_api import _create_order as create_fn
	elif action == "convert_to_order":
		from dms_erp.sales.quotation_api import _convert_to_order as create_fn
	else:
		frappe.throw(_("Unknown credit-limit action: {0}").format(action), frappe.ValidationError)

	from dms_erp.sales.credit_limit import credit_limit_approved

	with credit_limit_approved():
		result = create_fn(**payload)
	return {"doctype": "Sales Order", "name": result["id"]}


def _apply_bay_size_change(doc) -> dict:
	"""Saves the new length/width/height now that the owner has signed. The payload is only the bay code and
	the sizes that were asked for; the other sizes are read from the bay as it is today."""
	from dms_erp.warehouse.bay_api import _change_bay_sizes

	result = _change_bay_sizes(**json.loads(doc.payload or "{}"))
	return {"doctype": "Warehouse", "name": result["id"]}


def _bay_size_preview(doc) -> dict:
	"""Before and after of a Pending Bay Size Change: sizes and the capacity they give, worked out without
	saving anything."""
	from dms_erp.warehouse.bay_api import GEOMETRY_FIELDS, _geometry_values
	from dms_erp.warehouse.utils import get_bay

	payload = json.loads(doc.payload or "{}")
	bay = get_bay(payload["code"])
	before = {key: bay.get(fieldname) for key, (fieldname, _label) in GEOMETRY_FIELDS.items()}
	after = {**before, **payload.get("sizes", {})}
	figures = _geometry_values(*after.values())
	return {
		"kind": "bay_size",
		"bay": bay.custom_bay_code,
		"before": {**before, "capacityBoxes": bay.custom_capacity_boxes},
		"after": {**after, "capacityBoxes": figures["custom_capacity_boxes"]},
	}


APPLIERS = {
	"Bay Size Change": _apply_bay_size_change,
	"Channel Override": _apply_document_creation,
	"Discount Over Price List": _apply_document_creation,
	"Pricing Override": _apply_document_creation,
	"Amend Or Cancel Submitted Document": _apply_amend_or_cancel,
	"Credit Limit Exceeded": _apply_credit_limit_exceeded,
	# sales.duplicate_order.gate_duplicate_order -- always targets "Sales Order"
	# the one way (order_api._create_order), same as Channel Override/Discount
	# Over Price List, so it shares their generic applier rather than needing
	# its own like Credit Limit Exceeded's dual create_order/convert_to_order.
	"Duplicate Order": _apply_document_creation,
}
