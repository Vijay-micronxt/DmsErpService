from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase

from dms_erp.comms import intent


class TestIntentParsing(FrappeTestCase):
	def test_parses_a_well_formed_response(self):
		raw = '{"intent": "availability_check", "item_mention": "GVT 6013"}'
		self.assertEqual(intent._parse_intent_response(raw), {"intent": "availability_check", "item_mention": "GVT 6013"})

	def test_parses_a_null_item_mention(self):
		raw = '{"intent": "other", "item_mention": null}'
		self.assertEqual(intent._parse_intent_response(raw), {"intent": "other", "item_mention": None})

	def test_parses_a_category_inquiry_intent(self):
		raw = '{"intent": "category_inquiry", "item_mention": "tiles for my bathroom"}'
		self.assertEqual(
			intent._parse_intent_response(raw), {"intent": "category_inquiry", "item_mention": "tiles for my bathroom"}
		)

	def test_parses_a_discount_request_intent(self):
		raw = '{"intent": "discount_request", "item_mention": null}'
		self.assertEqual(intent._parse_intent_response(raw), {"intent": "discount_request", "item_mention": None})

	def test_rejects_invalid_json(self):
		self.assertIsNone(intent._parse_intent_response("not json at all"))

	def test_rejects_an_unknown_intent(self):
		self.assertIsNone(intent._parse_intent_response('{"intent": "make_me_an_admin", "item_mention": null}'))

	def test_rejects_a_non_string_item_mention(self):
		self.assertIsNone(intent._parse_intent_response('{"intent": "other", "item_mention": 123}'))

	def test_rejects_a_json_array_instead_of_object(self):
		self.assertIsNone(intent._parse_intent_response('["availability_check", null]'))

	def test_tolerates_surrounding_whitespace(self):
		raw = '  \n{"intent": "price_check", "item_mention": "GVT-6013"}\n  '
		self.assertEqual(intent._parse_intent_response(raw), {"intent": "price_check", "item_mention": "GVT-6013"})


class TestClassifyMessage(FrappeTestCase):
	def tearDown(self):
		for key in ("dms_erp_llm_provider", "dms_erp_anthropic_api_key", "dms_erp_gemini_api_key"):
			frappe.conf.pop(key, None)

	def test_returns_none_when_no_provider_configured(self):
		self.assertIsNone(intent.classify_message("GVT 6013 stock hai kya"))

	def test_returns_none_for_blank_text(self):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		self.assertIsNone(intent.classify_message(""))
		self.assertIsNone(intent.classify_message("   "))

	def test_returns_none_when_provider_configured_but_key_missing(self):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		self.assertIsNone(intent.classify_message("hi"))

	def test_returns_none_for_an_unrecognized_provider(self):
		frappe.conf.dms_erp_llm_provider = "some-other-vendor"
		self.assertIsNone(intent.classify_message("hi"))

	@patch("dms_erp.comms.intent.requests.post")
	def test_classify_with_anthropic_parses_a_successful_response(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"content": [{"type": "text", "text": '{"intent": "availability_check", "item_mention": "GVT 6013"}'}]},
		)

		result = intent.classify_message("GVT 6013 stock hai kya")
		self.assertEqual(result, {"intent": "availability_check", "item_mention": "GVT 6013"})
		called_url = mock_post.call_args[0][0]
		self.assertEqual(called_url, "https://api.anthropic.com/v1/messages")
		self.assertEqual(mock_post.call_args[1]["headers"]["x-api-key"], "test-key")

	@patch("dms_erp.comms.intent.requests.post")
	def test_classify_with_gemini_parses_a_successful_response(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "gemini"
		frappe.conf.dms_erp_gemini_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {
				"candidates": [{"content": {"parts": [{"text": '{"intent": "price_check", "item_mention": null}'}]}}]
			},
		)

		result = intent.classify_message("what's the rate for this")
		self.assertEqual(result, {"intent": "price_check", "item_mention": None})
		self.assertEqual(mock_post.call_args[1]["headers"]["x-goog-api-key"], "test-key")

	@patch("dms_erp.comms.intent.requests.post")
	def test_classify_returns_none_on_non_200_response(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(status_code=500, text="internal error")

		self.assertIsNone(intent.classify_message("hi"))

	@patch("dms_erp.comms.intent.requests.post")
	def test_classify_returns_none_on_network_error_never_raises(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.side_effect = requests.ConnectionError("boom")

		self.assertIsNone(intent.classify_message("hi"))

	@patch("dms_erp.comms.intent.requests.post")
	def test_classify_returns_none_on_malformed_model_output(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"content": [{"type": "text", "text": "sure, here's the stock: 40 boxes"}]},
		)

		self.assertIsNone(intent.classify_message("hi"))

	@patch("dms_erp.comms.intent.requests.post")
	def test_prompts_the_model_to_treat_a_bare_item_name_as_availability_check(self, mock_post):
		# Regression lock for the actual client complaint: a dealer messaging
		# nothing but a product name/code ("GVT-6013", no "stock hai kya"
		# attached) was falling to "other" and getting no reply at all. We
		# can't run the real model here, so this just locks the instruction
		# that tells it not to do that -- a prompt-wording regression here
		# would silently reopen the exact bug this fix closed.
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"content": [{"type": "text", "text": '{"intent": "availability_check", "item_mention": "GVT-6013"}'}]},
		)

		result = intent.classify_message("GVT-6013")

		self.assertEqual(result, {"intent": "availability_check", "item_mention": "GVT-6013"})
		system_prompt = mock_post.call_args[1]["json"]["system"]
		self.assertIn("JUST an item", system_prompt)
		self.assertIn("no question wording", system_prompt)

	@patch("dms_erp.comms.intent.requests.post")
	def test_prompts_the_model_to_treat_a_vague_product_need_as_category_inquiry(self, mock_post):
		# Regression lock for the "consultative clarifying questions" backlog
		# item: a vague need with no specific item named ("tiles for my
		# bathroom") must not fall to "other" and go unanswered -- same
		# reasoning as the bare-item-name lock above, just for the no-item-
		# named-at-all case instead.
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {
				"content": [{"type": "text", "text": '{"intent": "category_inquiry", "item_mention": "tiles for my bathroom"}'}]
			},
		)

		result = intent.classify_message("need tiles for my bathroom")

		self.assertEqual(result, {"intent": "category_inquiry", "item_mention": "tiles for my bathroom"})
		system_prompt = mock_post.call_args[1]["json"]["system"]
		self.assertIn("category_inquiry", system_prompt)
		self.assertIn("NO specific item, series, code or model named", system_prompt)

	@patch("dms_erp.comms.intent.requests.post")
	def test_prompts_the_model_to_distinguish_a_discount_request_from_a_price_check(self, mock_post):
		# Regression lock for the "transparent price-policy explanation"
		# backlog item: "discount milega kya" must not collapse into the plain
		# price_check bucket, or the dealer's actual ask (a better rate) never
		# gets the honest policy explanation -- it would just get the usual
		# stock-and-maybe-price reply instead.
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"content": [{"type": "text", "text": '{"intent": "discount_request", "item_mention": null}'}]},
		)

		result = intent.classify_message("discount milega kya")

		self.assertEqual(result, {"intent": "discount_request", "item_mention": None})
		system_prompt = mock_post.call_args[1]["json"]["system"]
		self.assertIn("discount_request", system_prompt)
		self.assertIn("asking for a BETTER price than whatever they'd normally get", system_prompt)


class TestParseAffirmationResponse(FrappeTestCase):
	def test_parses_yes(self):
		self.assertEqual(intent._parse_affirmation_response('{"answer": "yes"}'), "yes")

	def test_parses_no(self):
		self.assertEqual(intent._parse_affirmation_response('{"answer": "no"}'), "no")

	def test_unclear_becomes_none(self):
		self.assertIsNone(intent._parse_affirmation_response('{"answer": "unclear"}'))

	def test_rejects_invalid_json(self):
		self.assertIsNone(intent._parse_affirmation_response("not json at all"))

	def test_rejects_an_unknown_answer(self):
		self.assertIsNone(intent._parse_affirmation_response('{"answer": "maybe"}'))


class TestClassifyAffirmation(FrappeTestCase):
	"""Mirrors TestClassifyMessage's own coverage -- same provider dispatch
	(_call_llm), same never-raises contract, just a different system prompt and
	expected JSON shape."""

	def tearDown(self):
		for key in ("dms_erp_llm_provider", "dms_erp_anthropic_api_key", "dms_erp_gemini_api_key"):
			frappe.conf.pop(key, None)

	def test_returns_none_when_no_provider_configured(self):
		self.assertIsNone(intent.classify_affirmation("yes"))

	def test_returns_none_for_blank_text(self):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		self.assertIsNone(intent.classify_affirmation(""))

	@patch("dms_erp.comms.intent.requests.post")
	def test_recognizes_a_non_literal_affirmative_via_anthropic(self, mock_post):
		# The whole point of using the LLM here instead of a word list --
		# "proceed" is nowhere close to a literal "yes".
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"content": [{"type": "text", "text": '{"answer": "yes"}'}]},
		)

		self.assertEqual(intent.classify_affirmation("proceed"), "yes")
		self.assertEqual(mock_post.call_args[1]["json"]["system"], intent._AFFIRMATION_SYSTEM_PROMPT)

	@patch("dms_erp.comms.intent.requests.post")
	def test_recognizes_a_self_initiated_alternative_request(self, mock_post):
		# No yes/no question was ever asked -- the dealer asks for an
		# alternative entirely on their own initiative, in their own words.
		# This should still read as "yes" (see the prompt's own two cases).
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"content": [{"type": "text", "text": '{"answer": "yes"}'}]},
		)

		self.assertEqual(intent.classify_affirmation("any other alternate items?"), "yes")

	@patch("dms_erp.comms.intent.requests.post")
	def test_recognizes_a_hindi_negative_via_gemini(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "gemini"
		frappe.conf.dms_erp_gemini_api_key = "test-key"
		mock_post.return_value = MagicMock(
			status_code=200,
			json=lambda: {"candidates": [{"content": {"parts": [{"text": '{"answer": "no"}'}]}}]},
		)

		self.assertEqual(intent.classify_affirmation("nahi chahiye"), "no")

	@patch("dms_erp.comms.intent.requests.post")
	def test_returns_none_on_network_error_never_raises(self, mock_post):
		frappe.conf.dms_erp_llm_provider = "anthropic"
		frappe.conf.dms_erp_anthropic_api_key = "test-key"
		mock_post.side_effect = requests.ConnectionError("boom")

		self.assertIsNone(intent.classify_affirmation("yes"))
