"""The emailed second step of the staff app's sign-in.

ERPNext's own two-factor setting only guards Desk's login page; the staff app signs in through
`auth.api.login`, which would otherwise stay password-only. So that there is one place to manage it,
whether a code is needed is decided by Frappe's own rule (`two_factor_is_enabled`: the System
Settings switch and the roles ticked for two-factor), and nothing here has a setting of its own.
Frappe's functions for sending and checking the code are not reused because they are tied to the
cookie login's request and cache the password; this keeps only a hash of the code.

Email only: whichever method System Settings names for Desk, the staff app sends the code by email.
Fails closed -- if the mail cannot be sent, nobody is signed in."""

import secrets
import time

import frappe
from frappe import _
from frappe.auth import get_login_attempt_tracker
from frappe.twofactor import two_factor_is_enabled

from dms_erp.auth.utils import hash_token

CODE_LENGTH = 6
TTL_SECONDS = 300
MAX_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 30
# Per user, across all their sign-ins, so a known password cannot be used to flood a mailbox or to
# collect a fresh set of guesses over and over.
MAX_CODES_PER_WINDOW = 6
CODE_WINDOW_SECONDS = 900

_CHALLENGE = "dms_login_otp:"


def is_required(user: str) -> bool:
	return bool(two_factor_is_enabled(user=user))


def start(user: str, device_id: str) -> dict:
	"""Emails a code and returns what the app needs to ask for it. No tokens are issued here."""
	challenge = secrets.token_urlsafe(24)
	data = {"user": user, "device_id": device_id, "expires": time.time() + TTL_SECONDS}
	return _send(challenge, data)


def verify(challenge: str, otp: str, device_id: str) -> str:
	"""The user this code signs in. The challenge is used up by a right code or too many wrong ones."""
	data = _load(challenge, device_id)
	tracker = get_login_attempt_tracker(data["user"])

	# Counted before comparing, with Redis's own increment, so parallel guesses cannot share one try.
	attempts_key = frappe.cache.make_key(_CHALLENGE + challenge + ":tries")
	tries = frappe.cache.incrby(attempts_key, 1)
	frappe.cache.expire(attempts_key, TTL_SECONDS)
	if tries > MAX_ATTEMPTS:
		_discard(challenge)
		frappe.throw(_("Too many wrong codes. Sign in again."), frappe.AuthenticationError)

	if not secrets.compare_digest(hash_token((otp or "").strip()), data["code"]):
		tracker.add_failure_attempt()
		frappe.throw(_("That code is not correct."), frappe.AuthenticationError)

	_discard(challenge)
	tracker.add_success_attempt()
	return data["user"]


def resend(challenge: str, device_id: str) -> dict:
	"""A new code for the same sign-in; the old one stops working. Wrong tries are not reset."""
	data = _load(challenge, device_id)
	wait = int(data["sent"] + RESEND_COOLDOWN_SECONDS - time.time())
	if wait > 0:
		frappe.throw(_("Wait {0} seconds before asking for another code.").format(wait), frappe.ValidationError)
	return _send(challenge, data)


def _send(challenge: str, data: dict) -> dict:
	count_key = frappe.cache.make_key("dms_login_otp_sent:" + data["user"])
	if frappe.cache.incrby(count_key, 1) == 1:
		frappe.cache.expire(count_key, CODE_WINDOW_SECONDS)
	elif int(frappe.cache.get(count_key)) > MAX_CODES_PER_WINDOW:
		frappe.throw(_("Too many codes were requested. Try again in a few minutes."), frappe.ValidationError)

	email = frappe.db.get_value("User", data["user"], "email") or data["user"]
	code = "".join(secrets.choice("0123456789") for _digit in range(CODE_LENGTH))
	frappe.sendmail(
		recipients=[email],
		subject=_("Your sign-in code"),
		message=_("Your sign-in code is <b>{0}</b>. It works for {1} minutes. If you did not try to sign in, change your password.").format(
			code, TTL_SECONDS // 60
		),
		now=True,
	)
	data.update(code=hash_token(code), sent=time.time())
	remaining = max(1, int(data["expires"] - time.time()))
	frappe.cache.set_value(_CHALLENGE + challenge, data, expires_in_sec=remaining)
	return {"otpRequired": True, "challenge": challenge, "sentTo": _masked(email), "expiresIn": remaining}


def _load(challenge: str, device_id: str) -> dict:
	data = frappe.cache.get_value(_CHALLENGE + (challenge or ""), expires=True)
	# The device must be the one that gave the password.
	if not data or data["device_id"] != device_id or data["expires"] < time.time():
		frappe.throw(_("This sign-in has expired. Sign in again."), frappe.AuthenticationError)
	return data


def _discard(challenge: str):
	frappe.cache.delete_value(_CHALLENGE + challenge)


def _masked(email: str) -> str:
	name, _at, domain = email.partition("@")
	return f"{name[:2]}***@{domain}"
