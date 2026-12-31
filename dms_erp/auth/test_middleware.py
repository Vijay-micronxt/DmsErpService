from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.auth import jwt_utils, middleware
from dms_erp.sales import dealer_portal_api
from dms_erp.warehouse.test_fixtures import make_dealer

TEST_PASSWORD = "Pa$$w0rd123!"


class _FakeRequest:
	def __init__(self, path: str):
		self.path = path


class _FakeKeyRequest:
	def __init__(self, path: str, authorization: str = "token key:secret"):
		self.path = path
		self.headers = {"Authorization": authorization}


class _FakeBearerRequest:
	"""Just enough of a Werkzeug request for authenticate_request() -- headers.get()
	and nothing else, since it never gets far enough to read .path when the token
	itself can't be verified."""

	def __init__(self, bearer_token: str):
		self.headers = {"Authorization": f"Bearer {bearer_token}"}


def _make_staff_user(email: str) -> str:
	if frappe.db.exists("User", email):
		frappe.delete_doc("User", email, force=True, ignore_permissions=True)
	doc = frappe.get_doc(
		{"doctype": "User", "email": email, "first_name": "Staff", "send_welcome_email": 0, "new_password": TEST_PASSWORD, "roles": [{"role": "DMS Sales"}]}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def _make_dealer_user(email: str) -> str:
	if frappe.db.exists("User", email):
		frappe.delete_doc("User", email, force=True, ignore_permissions=True)
	doc = frappe.get_doc(
		{"doctype": "User", "email": email, "first_name": "Dealer", "send_welcome_email": 0, "roles": [{"role": "DMS Dealer"}]}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


class TestDealerScopeMiddleware(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.staff_user = _make_staff_user("middleware.staff@pacific.test")
		cls.dealer_user = _make_dealer_user("middleware.dealer@pacific.test")

	def test_dealer_only_session_is_blocked_from_the_staff_api_surface(self):
		request = _FakeRequest("/api/method/dms_erp.sales.inquiry_api.list_inquiries")
		with self.assertRaises(frappe.PermissionError):
			middleware._enforce_dealer_scope(request, self.dealer_user)

	def test_dealer_only_session_is_allowed_onto_the_dealer_portal_surface(self):
		request = _FakeRequest("/api/method/dms_erp.sales.dealer_portal_api.get_catalog")
		middleware._enforce_dealer_scope(request, self.dealer_user)  # must not raise

	def test_dealer_only_session_is_allowed_onto_its_own_auth_endpoints(self):
		request = _FakeRequest("/api/method/dms_erp.auth.dealer_api.request_otp")
		middleware._enforce_dealer_scope(request, self.dealer_user)  # must not raise

	def test_staff_session_is_never_scoped_even_on_a_dealer_portal_path(self):
		request = _FakeRequest("/api/method/dms_erp.sales.inquiry_api.list_inquiries")
		middleware._enforce_dealer_scope(request, self.staff_user)  # must not raise

	def test_a_user_holding_both_dealer_and_a_staff_role_is_treated_as_staff(self):
		frappe.get_doc("User", self.dealer_user).add_roles("DMS Sales")
		try:
			request = _FakeRequest("/api/method/dms_erp.sales.inquiry_api.list_inquiries")
			middleware._enforce_dealer_scope(request, self.dealer_user)  # must not raise
		finally:
			frappe.get_doc("User", self.dealer_user).remove_roles("DMS Sales")


class TestAuthenticateRequestNeverBreaksAnotherAppsBearerTraffic(FrappeTestCase):
	"""authenticate_request() is a global before_request hook -- it runs on every
	request to the site, not just dms_erp's own. A real deploy report: with
	dms_erp_jwt_keys/dms_erp_jwt_active_kid unset in site_config.json (not
	auto-generated -- see README), a separate installed app's own Bearer-token
	traffic (an MCP server's OAuth-authenticated calls) started 500ing site-wide,
	because jwt_utils.decode_access_token's SigningKeyNotConfigured (a plain
	Exception, not a jwt.PyJWTError) propagated out of this hook uncaught."""

	def setUp(self):
		frappe.set_user("Guest")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None

	@patch("dms_erp.auth.jwt_utils.decode_access_token")
	def test_an_unconfigured_signing_key_never_raises_out_of_the_hook(self, mock_decode):
		# Simulates dms_erp_jwt_keys/dms_erp_jwt_active_kid being unset in
		# site_config.json -- decode_access_token raises SigningKeyNotConfigured
		# for any Bearer token, dms_erp's own or a completely different app's.
		mock_decode.side_effect = jwt_utils.SigningKeyNotConfigured("JWT signing keys are not configured.")
		frappe.local.request = _FakeBearerRequest("some-other-apps-oauth-token")

		middleware.authenticate_request()  # must not raise

		self.assertEqual(frappe.session.user, "Guest")

	def test_a_non_jwt_bearer_token_never_raises_out_of_the_hook(self):
		# Belt-and-suspenders real-world case even with signing keys configured:
		# another app's own (non-JWT, or JWT-shaped-but-foreign) Bearer token must
		# still leave the request as Guest, not crash.
		frappe.local.request = _FakeBearerRequest("not-a-jwt-at-all")

		middleware.authenticate_request()  # must not raise

		self.assertEqual(frappe.session.user, "Guest")


class TestAnExpiredOrEndedLoginIsAnswered401(FrappeTestCase):
	"""Answered as Guest it was a 403 ("Login to access"), which the app showed as an error. A 401 is the
	signal to refresh the token and try again."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.conf.dms_erp_jwt_keys = {"mw-kid": "middleware-test-secret"}
		frappe.conf.dms_erp_jwt_active_kid = "mw-kid"
		cls.user = _make_staff_user("middleware.expiry@pacific.test")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_jwt_keys", None)
		frappe.conf.pop("dms_erp_jwt_active_kid", None)
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Guest")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None

	def _session(self):
		return frappe.get_doc(
			{"doctype": "Auth Session", "user": self.user, "device_id": "mw-dev", "refresh_token_hash": frappe.generate_hash(length=64),
			"issued_at": frappe.utils.now_datetime(), "expires_at": frappe.utils.add_days(frappe.utils.now_datetime(), 1)}
		).insert(ignore_permissions=True)

	def test_an_expired_token_is_a_401(self):
		session = self._session()
		with patch("dms_erp.auth.jwt_utils.time.time", return_value=1_000):
			token, _ttl = jwt_utils.encode_access_token(self.user, session.name)
		frappe.local.request = _FakeBearerRequest(token)
		with self.assertRaises(frappe.AuthenticationError):
			middleware.authenticate_request()

	def test_a_token_of_an_ended_session_is_a_401(self):
		session = self._session()
		token, _ttl = jwt_utils.encode_access_token(self.user, session.name)
		frappe.db.set_value("Auth Session", session.name, "revoked_at", frappe.utils.now_datetime())
		frappe.local.request = _FakeBearerRequest(token)
		with self.assertRaises(frappe.AuthenticationError):
			middleware.authenticate_request()

	def test_a_good_token_still_signs_in(self):
		session = self._session()
		token, _ttl = jwt_utils.encode_access_token(self.user, session.name)
		frappe.local.request = _FakeBearerRequest(token)
		middleware.authenticate_request()
		self.assertEqual(frappe.session.user, self.user)


class TestDealerApiKeyIsConfinedLikeALoginToken(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.staff_user = _make_staff_user("apikey.staff@pacific.test")
		cls.dealer_user = _make_dealer_user("apikey.dealer@pacific.test")

	def _call(self, request, user):
		before, was = getattr(frappe.local, "request", None), frappe.session.user
		frappe.local.request = request
		frappe.set_user(user)
		try:
			middleware.confine_dealer_api_key()
		finally:
			frappe.local.request = before
			frappe.set_user(was)

	def test_a_dealer_key_is_blocked_from_the_staff_api_surface(self):
		for scheme in ("token key:secret", "Basic a2V5OnNlY3JldA=="):
			with self.assertRaises(frappe.PermissionError):
				self._call(_FakeKeyRequest("/api/method/dms_erp.sales.inquiry_api.list_inquiries", scheme), self.dealer_user)

	def test_a_dealer_key_is_blocked_from_the_generic_resource_api_too(self):
		with self.assertRaises(frappe.PermissionError):
			self._call(_FakeKeyRequest("/api/resource/Customer"), self.dealer_user)

	def test_a_dealer_key_may_use_the_dealer_portal_endpoints(self):
		self._call(_FakeKeyRequest("/api/method/dms_erp.sales.dealer_portal_api.get_catalog"), self.dealer_user)  # must not raise

	def test_a_dealer_key_reaches_items_and_enquiries_only(self):
		prefix = "/api/method/dms_erp.sales.dealer_portal_api."
		self.assertEqual(len(middleware.DEALER_API_KEY_METHODS), 7)
		for method in middleware.DEALER_API_KEY_METHODS:
			self.assertTrue(callable(frappe.get_attr(method)))  # a renamed endpoint must not drop out silently
			self._call(_FakeKeyRequest(f"/api/method/{method}"), self.dealer_user)  # must not raise
		for name in ("list_my_orders", "accept_quotation", "cancel_my_order", "list_my_invoices", "my_dues", "request_quotation"):
			with self.assertRaises(frappe.PermissionError):
				self._call(_FakeKeyRequest(prefix + name), self.dealer_user)

	def test_a_staff_key_such_as_the_tally_agents_is_not_confined(self):
		self._call(_FakeKeyRequest("/api/method/dms_erp.warehouse.tally_vouchers.receive_tally_vouchers"), self.staff_user)  # must not raise

	def test_a_login_token_and_a_cookie_session_are_left_to_their_own_checks(self):
		path = "/api/method/dms_erp.sales.inquiry_api.list_inquiries"
		self._call(_FakeKeyRequest(path, "Bearer abc"), self.dealer_user)  # authenticate_request already confined it
		self._call(_FakeKeyRequest(path, ""), self.dealer_user)

	def test_no_user_yet_means_nothing_to_confine(self):
		self._call(_FakeKeyRequest("/api/method/dms_erp.sales.inquiry_api.list_inquiries"), "Guest")  # must not raise

	def test_a_dealer_api_needs_the_dealer_role_when_called_with_a_key(self):
		dealer = make_dealer("API Key Role Test Dealer")
		frappe.db.set_value("User", self.staff_user, "custom_dealer", dealer)  # Dealer set, role forgotten
		frappe.db.set_value("User", self.dealer_user, "custom_dealer", dealer)
		before, was = getattr(frappe.local, "request", None), frappe.session.user
		try:
			path = "/api/method/dms_erp.sales.dealer_portal_api.my_profile"
			frappe.local.request = _FakeKeyRequest(path)
			frappe.set_user(self.staff_user)
			with self.assertRaises(frappe.PermissionError):
				dealer_portal_api._current_dealer()
			frappe.set_user(self.dealer_user)
			self.assertEqual(dealer_portal_api._current_dealer(), dealer)
			# the app's login token is left as it was
			frappe.local.request = _FakeKeyRequest(path, "Bearer abc")
			frappe.set_user(self.staff_user)
			self.assertEqual(dealer_portal_api._current_dealer(), dealer)
		finally:
			frappe.local.request = before
			frappe.set_user(was)
			for user in (self.staff_user, self.dealer_user):
				frappe.db.set_value("User", user, "custom_dealer", None)

	def test_a_dealer_key_deals_only_in_the_dealers_own_catalogue(self):
		dealer = make_dealer("API Key Catalogue Test Dealer")  # nothing switched on for this dealer
		frappe.db.set_value("User", self.dealer_user, "custom_dealer", dealer)
		before, was = getattr(frappe.local, "request", None), frappe.session.user
		try:
			frappe.local.request = _FakeKeyRequest("/api/method/dms_erp.sales.dealer_portal_api.get_catalog")
			frappe.set_user(self.dealer_user)
			self.assertEqual(dealer_portal_api.get_catalog()["total"], 0)
			self.assertEqual(dealer_portal_api.get_catalog(scope="other")["total"], 0)
			other = [{"item": "NOT-SWITCHED-ON", "qty": 1}]
			for call, args in (
				(dealer_portal_api.get_item, ("NOT-SWITCHED-ON",)),
				(dealer_portal_api.check_availability, (other,)),
				(dealer_portal_api.raise_inquiry, ("NOT-SWITCHED-ON", 1)),
				(dealer_portal_api.raise_inquiries, (other,)),
			):
				with self.assertRaisesRegex(frappe.PermissionError, "not a valid item"):
					call(*args)
		finally:
			frappe.local.request = before
			frappe.set_user(was)
			frappe.db.set_value("User", self.dealer_user, "custom_dealer", None)

	def test_a_dealer_key_gets_no_price_stock_count_or_internal_field(self):
		item = {"id": "A", "price": 450, "availableStockQty": 12, "defaultSupplier": "S", "topBatches": [1], "moq": 5}
		enquiry = {"id": "INQ", "prices": {"l": 450}, "assignedTo": "x@y.z", "linkedQuotation": "QTN",
			"remarks": "staff note", "items": [{"productId": "A", "qty": 1, "factoryCheckBoxes": 3}]}
		before = getattr(frappe.local, "request", None)
		try:
			frappe.local.request = _FakeKeyRequest("/api/method/dms_erp.sales.dealer_portal_api.get_item")
			self.assertEqual(dealer_portal_api._item_for_key(item), {"id": "A", "inStock": True})
			self.assertEqual(dealer_portal_api._enquiry_for_key(enquiry), {"id": "INQ", "items": [{"productId": "A", "qty": 1}]})
			frappe.local.request = _FakeKeyRequest("/x", "Bearer abc")  # the app is left as it was
			self.assertEqual(dealer_portal_api._item_for_key(item), item)
			self.assertEqual(dealer_portal_api._enquiry_for_key(enquiry), enquiry)
		finally:
			frappe.local.request = before

	def test_the_hook_is_registered(self):
		self.assertIn("dms_erp.auth.middleware.confine_dealer_api_key", frappe.get_hooks("auth_hooks", app_name="dms_erp"))


class _FakeEnvironRequest:
	"""What resolve_dealer_alias touches: headers read from the WSGI environ it rewrites, as Werkzeug's do."""

	def __init__(self, authorization: str):
		from werkzeug.datastructures import EnvironHeaders

		self.environ = {"HTTP_AUTHORIZATION": authorization}
		self.headers = EnvironHeaders(self.environ)


class TestDealerApiAlias(FrappeTestCase):
	"""A dealer sends the same `token <key>:<secret>` header with an alias pair in it; the hook swaps in the real one."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from frappe.core.doctype.user.user import generate_keys

		cls.dealer = make_dealer("Alias Test Dealer")
		cls.user = _make_dealer_user("alias.dealer@pacific.test")
		frappe.db.set_value("User", cls.user, "custom_dealer", cls.dealer)
		frappe.set_user("Administrator")
		generate_keys(cls.user)

	def _real_pair(self) -> tuple[str, str]:
		from frappe.utils.password import get_decrypted_password

		return frappe.db.get_value("User", self.user, "api_key"), get_decrypted_password("User", self.user, "api_secret")

	def _alias(self):
		doc = frappe.get_doc({"doctype": "Dealer API Alias", "user": self.user})
		doc.flags.quiet = True
		doc.insert(ignore_permissions=True)
		return doc, doc.flags.plain_secret

	def _resolve(self, authorization: str) -> str:
		request = _FakeEnvironRequest(authorization)
		middleware.resolve_dealer_alias(request)
		return request.environ["HTTP_AUTHORIZATION"]

	def test_an_alias_pair_becomes_the_users_real_pair(self):
		doc, secret = self._alias()
		real_key, real_secret = self._real_pair()
		self.assertEqual(self._resolve(f"token {doc.alias_key}:{secret}"), f"token {real_key}:{real_secret}")
		self.assertNotIn(secret, doc.secret_hash)  # only a hash is kept

	def test_a_wrong_secret_a_disabled_alias_and_garbage_are_left_alone(self):
		doc, secret = self._alias()
		for header in (f"token {doc.alias_key}:not-the-secret", "token nokey:nosecret", "token onlyonepart", "token a:b:c", "Basic abc"):
			self.assertEqual(self._resolve(header), header)
		frappe.db.set_value("Dealer API Alias", doc.name, "disabled", 1)
		header = f"token {doc.alias_key}:{secret}"
		self.assertEqual(self._resolve(header), header)

	def test_a_real_key_and_a_login_token_still_work_untouched(self):
		real_key, real_secret = self._real_pair()
		for header in (f"token {real_key}:{real_secret}", "Bearer abc.def.ghi"):
			self.assertEqual(self._resolve(header), header)

	def test_the_alias_follows_the_user_when_the_keys_are_regenerated(self):
		from frappe.core.doctype.user.user import generate_keys

		doc, secret = self._alias()
		new_secret = generate_keys(self.user)["api_secret"]
		new_key = frappe.db.get_value("User", self.user, "api_key")
		self.assertEqual(self._resolve(f"token {doc.alias_key}:{secret}"), f"token {new_key}:{new_secret}")

	def test_an_alias_is_only_for_a_dealer_only_user_with_keys(self):
		staff = _make_staff_user("alias.staff@pacific.test")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({"doctype": "Dealer API Alias", "user": staff}).insert(ignore_permissions=True)
		nokeys = _make_dealer_user("alias.nokeys@pacific.test")
		frappe.db.set_value("User", nokeys, "custom_dealer", self.dealer)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({"doctype": "Dealer API Alias", "user": nokeys}).insert(ignore_permissions=True)

	def test_the_hook_runs_first_in_authenticate_request(self):
		doc, secret = self._alias()
		before = getattr(frappe.local, "request", None)
		frappe.local.request = _FakeEnvironRequest(f"token {doc.alias_key}:{secret}")
		try:
			middleware.authenticate_request()
			real_key, real_secret = self._real_pair()
			self.assertEqual(frappe.local.request.environ["HTTP_AUTHORIZATION"], f"token {real_key}:{real_secret}")
		finally:
			frappe.local.request = before
