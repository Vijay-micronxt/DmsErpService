import hashlib
import secrets

import frappe

# Order matters: this is priority for `primary_role`, highest-privilege first.
APP_ROLE_SLUGS = {
	"DMS Management": "management",
	"DMS Finance": "finance",
	"DMS Purchase": "purchase",
	"DMS Warehouse": "warehouse",
	"DMS Sales": "sales",
}
APP_ROLE_PRIORITY = list(APP_ROLE_SLUGS.keys())
ACCOUNTS_ROLES = {"Accounts User", "Accounts Manager"}


def generate_opaque_token() -> str:
	return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
	return hashlib.sha256(token.encode("utf-8")).hexdigest()


def resolve_app_roles(user_roles) -> list[str]:
	"""Every DMS role slug the user holds, highest-privilege first -- a user with both DMS
	Management and DMS Sales gets ["management", "sales"], not just one."""
	user_roles = set(user_roles)
	return [APP_ROLE_SLUGS[role] for role in APP_ROLE_PRIORITY if role in user_roles]


def resolve_session_roles(user_roles) -> list[str]:
	"""The roles a signed-in person works as. ERPNext's own Accounts staff hold no DMS role and work as
	finance. Kept out of resolve_app_roles, which the user screen reads and writes back: there it would
	turn an Accounts user into a DMS Finance one on the next save."""
	app_roles = resolve_app_roles(user_roles)
	if not app_roles and ACCOUNTS_ROLES & set(user_roles):
		return ["finance"]
	return app_roles


def resolve_primary_role(user_roles) -> str | None:
	app_roles = resolve_session_roles(user_roles)
	return app_roles[0] if app_roles else None


def build_user_profile(user: str) -> dict:
	doc = frappe.get_cached_doc("User", user)
	roles = frappe.get_roles(user)
	app_roles = resolve_session_roles(roles)
	return {
		"name": doc.name,
		"email": doc.email,
		"full_name": doc.full_name,
		"roles": roles,
		"app_roles": app_roles,
		"primary_role": resolve_primary_role(roles),
		# BRD C.13 — set only for a dealer-portal account (role DMS Dealer); None for
		# every staff account. dealer_portal_api resolves its dealer identity from this
		# same field directly rather than trusting anything client-supplied.
		"dealer": doc.get("custom_dealer"),
	}
