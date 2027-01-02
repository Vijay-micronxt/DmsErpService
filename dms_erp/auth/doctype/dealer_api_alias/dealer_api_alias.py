"""A made-up key and secret a dealer's software sends in place of the User's real API key and secret.

The dealer keeps the request exactly as documented (`Authorization: token <key>:<secret>`); only the two
values differ. `auth.middleware.resolve_dealer_alias` swaps them for the User's real pair before Frappe checks
the key, so everything after (the dealer-only lock, the seven endpoints, the dealer's own catalogue, no
prices) is unchanged.

Why a table, not the real pair run through an encoding: Base64 is undone by anyone who sees it, and a
cipher of the pair makes strings of 100+ characters. A random short pair mapped here stays short, and it can
be switched off without regenerating the User's keys (which would also break the dealer's own copy).

The real secret is not copied here. It is read from the User when a request arrives, so a User whose keys
were regenerated keeps working under the same alias; to stop an alias, disable it. The alias secret is
kept only as a hash (it is random and long, so a plain SHA-256 is enough) and shown once on creation."""

import hashlib
import hmac
import secrets

import frappe
from frappe import _
from frappe.model.document import Document


def hash_secret(secret: str) -> str:
	return hashlib.sha256(secret.encode()).hexdigest()


def secret_matches(secret: str, secret_hash: str | None) -> bool:
	return bool(secret_hash) and hmac.compare_digest(hash_secret(secret), secret_hash)


class DealerAPIAlias(Document):
	def before_insert(self):
		self._assert_dealer_key_user()
		self.alias_key = secrets.token_hex(6)
		self.flags.plain_secret = secrets.token_urlsafe(18)
		self.secret_hash = hash_secret(self.flags.plain_secret)

	def after_insert(self):
		if self.flags.get("quiet"):
			return
		frappe.msgprint(
			_("Give the dealer these in place of the API key and secret. The secret cannot be shown again.")
			+ f"<br><br><b>{_('Alias key')}:</b> {self.alias_key}<br><b>{_('Alias secret')}:</b> {self.flags.plain_secret}",
			title=_("Dealer API alias"),
			indicator="green",
		)

	def _assert_dealer_key_user(self):
		from dms_erp.auth.api import STAFF_ROLES

		user = frappe.db.get_value("User", self.user, ["api_key", "custom_dealer"], as_dict=True)
		roles = set(frappe.get_roles(self.user))
		if not user or not user.custom_dealer or "DMS Dealer" not in roles or roles & set(STAFF_ROLES):
			frappe.throw(
				_("{0} is not a dealer-only user: it needs the role DMS Dealer, a Dealer, and no staff role.").format(self.user)
			)
		if not user.api_key:
			frappe.throw(_("Generate keys for {0} first (User > API Access > Generate Keys).").format(self.user))


@frappe.whitelist(methods=["POST"])
def create_dealer_api_alias(user: str) -> dict:
	"""For a script or a support tool; Desk users just add a Dealer API Alias. The secret is in this reply only."""
	frappe.only_for("System Manager")
	doc = frappe.get_doc({"doctype": "Dealer API Alias", "user": user})
	doc.flags.quiet = True
	doc.insert()
	return {"apiKey": doc.alias_key, "apiSecret": doc.flags.plain_secret}
