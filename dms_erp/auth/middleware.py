"""before_request hook: resolves our own JWT bearer tokens to frappe.session.user.

This intentionally bypasses Frappe's cookie-based LoginManager entirely — there is no
`sid` cookie in play for staff-app traffic, so CSRF validation (which only triggers for
cookie-backed sessions) never engages either. If no/garbage Authorization header is
present we simply do nothing and leave the request as Guest; frappe.whitelist's own
allow_guest=False check then rejects any protected staff-app endpoint with a clean
PermissionError, so there's no need to raise here.

Because this hook is registered globally (`before_request`, not scoped to this app's
own routes), it runs on *every* request to the site -- including another installed
app's own Bearer-token traffic, e.g. an MCP server app's OAuth-authenticated calls.
A real deploy hit exactly this: `dms_erp_jwt_keys`/`dms_erp_jwt_active_kid` hadn't
been set in site_config.json yet (see README's "Required site_config.json keys" --
deliberately not auto-generated), so jwt_utils.decode_access_token raised
SigningKeyNotConfigured -- a plain Exception, not a jwt.PyJWTError -- for *any* request
bearing an `Authorization: Bearer ...` header, dms_erp's own or not. That propagated
out of this before_request hook uncaught, turning into a 500 on every Bearer-token
request to the whole site (Desk/cookie-based browsing was unaffected, which is why
only the Bearer-token-authenticated MCP connector broke). Caught alongside
PyJWTError below for the same reason as everything else in this function: dms_erp not
being fully configured yet must never take down another app's auth on the same site.

BRD C.13 / Part B.2: "[the middleware] restricts access... enforces dealer-wise
catalog/pricing/eligibility... exposes only required APIs". A dealer-portal account
(role DMS Dealer, no staff role) resolving here is confined to the dealer-portal API
surface below -- everything else in this app (list_inquiries, list_orders, get_dealer,
the whole staff read surface) has never needed a role check on its GET endpoints,
because until dealer accounts existed only staff could ever log in at all. That
assumption breaks the moment a dealer session exists, so this is the one place that
enforces it, rather than auditing and re-gating every read endpoint across the app.
"""

import frappe
import jwt as pyjwt
from frappe.utils.password import get_decrypted_password

from dms_erp.auth import jwt_utils
from dms_erp.auth.api import STAFF_ROLES
from dms_erp.auth.doctype.dealer_api_alias.dealer_api_alias import secret_matches

BEARER_PREFIX = "Bearer "

DEALER_PORTAL_PREFIXES = (
	"dms_erp.auth.dealer_api.",
	"dms_erp.sales.dealer_portal_api.",
)


# What a dealer company's own software may do with its API key: read items and raise/read enquiries, nothing
# else (the client's scope). The app a dealer signs in to keeps every dealer endpoint.
DEALER_API_KEY_METHODS = frozenset(
	f"dms_erp.sales.dealer_portal_api.{name}"
	for name in (
		"get_catalog",
		"get_item",
		"check_availability",
		"raise_inquiry",
		"raise_inquiries",
		"list_my_enquiries",
		"get_my_enquiry",
	)
)


def _enforce_dealer_scope(request, user: str):
	roles = set(frappe.get_roles(user))
	if "DMS Dealer" not in roles or roles & set(STAFF_ROLES):
		return  # not a dealer-only account -- the ordinary staff role gates apply as normal

	method_path = request.path.removeprefix("/api/method/")
	if not method_path.startswith(DEALER_PORTAL_PREFIXES):
		frappe.throw("This account can only access the dealer portal.", frappe.PermissionError)


def signed_in_with_api_key() -> bool:
	request = getattr(frappe.local, "request", None)
	if not request:
		return False
	return (request.headers.get("Authorization") or "").split(" ")[0].lower() in ("token", "basic")


def resolve_dealer_alias(request) -> None:
	"""Swap a dealer's alias key and secret for the User's real ones, before Frappe checks the key.

	The dealer's request is the documented one (`Authorization: token <key>:<secret>`); the values in it are the
	alias pair made under Dealer API Alias. Frappe's own check of the key runs after the `before_request` hooks
	(frappe.app.application: init_request, then validate_auth), so rewriting the header here is enough.

	Anything that is not a live alias with the right secret is left exactly as it came: a real key (already
	issued ones keep working), a wrong secret, a disabled alias and garbage all fall through to Frappe's own
	refusal, which says no more than "invalid key" whichever of them it was. Nothing here may raise: this hook
	sees every request to the site, other apps' included (see this module's docstring)."""
	try:
		parts = (request.headers.get("Authorization") or "").split(" ")
		if len(parts) != 2 or parts[0].lower() != "token":
			return
		pair = parts[1].split(":")
		if len(pair) != 2:
			return
		alias = frappe.db.get_value("Dealer API Alias", {"alias_key": pair[0], "disabled": 0}, ["user", "secret_hash"], as_dict=True)
		if not alias or not secret_matches(pair[1], alias.secret_hash):
			return
		api_key = frappe.db.get_value("User", alias.user, "api_key")
		api_secret = get_decrypted_password("User", alias.user, "api_secret", raise_exception=False)
		if api_key and api_secret:
			request.environ["HTTP_AUTHORIZATION"] = f"token {api_key}:{api_secret}"
	except Exception:  # noqa: BLE001 -- a hook on every request must never turn a lookup problem into a 500
		frappe.log_error(title="Dealer API alias lookup failed")


def authenticate_request():
	request = frappe.local.request
	if not request:
		return

	resolve_dealer_alias(request)

	auth_header = request.headers.get("Authorization")
	if not auth_header or not auth_header.startswith(BEARER_PREFIX):
		return

	token = auth_header[len(BEARER_PREFIX):].strip()
	if not token:
		return

	try:
		payload = jwt_utils.decode_access_token(token)
	except pyjwt.ExpiredSignatureError:
		# The signature was checked first, so this is our own token and only its time ran out. Answered as 401
		# (it fell through to Guest, which Frappe answers with 403 "Login to access") so the app knows to
		# refresh and retry instead of showing an error.
		frappe.throw("Access token expired", frappe.AuthenticationError)
	except (pyjwt.PyJWTError, jwt_utils.SigningKeyNotConfigured):
		return

	user = payload.get("sub")
	session_name = payload.get("sid")
	if not user or not session_name:
		return

	session = frappe.db.get_value(
		"Auth Session", session_name, ["user", "revoked_at"], as_dict=True
	)
	if not session or session.user != user:
		return
	if session.revoked_at:
		frappe.throw("This session has ended", frappe.AuthenticationError)

	# frappe.set_user() resets frappe.local.form_dict as a side effect (it's normally
	# called before the request body/query string has been parsed). This hook runs
	# after that parsing, so the request's args would otherwise be silently wiped out.
	form_dict = frappe.local.form_dict
	frappe.set_user(user)
	frappe.local.form_dict = form_dict

	_enforce_dealer_scope(request, user)


def confine_dealer_api_key():
	"""`auth_hooks` entry: the dealer-only lock for a dealer's own system calling with an ERPNext API key + secret.

	A dealer company's software signs in with `Authorization: token <key>:<secret>` (generated on a User under
	"API Access") instead of a login token. Frappe turns the key into that User on its own, and `_current_dealer()`
	then finds the dealer from `User.custom_dealer`, so the dealer endpoints work unchanged. What Frappe does not do
	is the confinement `authenticate_request` gives a login token: without this a dealer's key could call every
	staff endpoint, most of which have never checked a role on a read (see this module's docstring). Registered as
	an auth hook because Frappe resolves the key after `before_request` has run, so only here is the user known.

	Only key logins are looked at. A login token was confined already, and a cookie session is the Desk's business.
	A staff user's key (the Tally agent's, say) is not a dealer-only account, so `_enforce_dealer_scope` lets it by."""
	if not signed_in_with_api_key():
		return
	user = frappe.session.user
	if not user or user == "Guest":
		return
	request = frappe.local.request
	_enforce_dealer_scope(request, user)
	roles = set(frappe.get_roles(user))
	dealer_only = "DMS Dealer" in roles and not roles & set(STAFF_ROLES)
	if dealer_only and request.path.removeprefix("/api/method/") not in DEALER_API_KEY_METHODS:
		frappe.throw("This API key can only be used for items and enquiries.", frappe.PermissionError)
