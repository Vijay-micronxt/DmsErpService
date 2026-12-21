"""BRD C.13 — the dealer-portal identity link. A dealer-portal User account (role
DMS Dealer, created on first successful OTP login — see dealer_api.verify_otp) is
tied back to the Customer it authenticates as via this one field. Every dealer-
portal endpoint (sales/dealer_portal_api.py) resolves its dealer identity from this
field on frappe.session.user, never from a caller-supplied dealer id -- that's the
whole security boundary a dealer session operates inside.
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# The two fields matter only on a dealer's account, so a staff User's form does not carry them.
_DEALER_ONLY = "eval:(doc.roles || []).some(r => r.role === 'DMS Dealer')"

CUSTOM_FIELDS = {
	"User": [
		{
			"fieldname": "custom_dealer",
			"fieldtype": "Link",
			"label": "Dealer",
			"options": "Customer",
			"insert_after": "user_details_tab",
			"depends_on": _DEALER_ONLY,
			"description": "Set only on dealer-portal accounts (role DMS Dealer).",
		},
		{
			"fieldname": "custom_dealer_phone",
			"fieldtype": "Data",
			"label": "Dealer Phone",
			"description": "The dealer number this portal account signs in with. Its role decides what the person can do. Empty means the dealer's main number.",
			"insert_after": "custom_dealer",
			"depends_on": _DEALER_ONLY,
			"read_only": 1,
		},
	],
}


def setup_auth():
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
