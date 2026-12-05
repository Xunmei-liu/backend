import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from backend.ai_provider import AIProviderError, is_configured, selected_provider, vision_json, privacy_preferences
from backend.descriptions.image_description import ASU_PROMPT, DESCRIPTION_SCHEMA, describe_image
from backend.pipeline.deck_detection import DeckError, detect_regions
from tests import test_decks as deck_tests


def completion(value, finish="stop", refusal=None):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason=finish, message=SimpleNamespace(content=json.dumps(value), refusal=refusal))])


@patch.dict(os.environ, {"AI_PROVIDER": "openrouter", "ACCESSFLOW_OPENROUTER_API_KEY": "test-key"})
class OpenRouterTests(unittest.TestCase):
    @patch("backend.ai_provider.OpenAI")
    def test_description_uses_original_prompt_and_privacy_constraints(self, factory):
        client = factory.return_value
        client.chat.completions.create.return_value = completion({
            "alt_text": "Protein structure.", "description": "Four structures.", "transcribed_text": "Primary"})
        output = describe_image(b"image")
        self.assertIn("## Transcribed text", output["summary"])
        args = client.chat.completions.create.call_args.kwargs
        self.assertEqual(args["model"], "openai/gpt-4o")
        self.assertEqual(args["messages"][1]["content"][0]["text"], ASU_PROMPT)
        self.assertEqual(args["messages"][1]["content"][1]["image_url"]["url"], "data:image/png;base64,aW1hZ2U=")
        self.assertEqual(args["extra_body"]["provider"], {
            "data_collection": "deny", "require_parameters": True,
            "only": ["OpenAI"], "allow_fallbacks": False})
        schema = args["response_format"]["json_schema"]["schema"]
        self.assertEqual(schema["type"], "object")
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(factory.call_args.kwargs["max_retries"], 0)
        client.close.assert_called_once()

    @patch("backend.ai_provider.OpenAI")
    def test_detection_validates_structured_coordinates(self, factory):
        call = factory.return_value.chat.completions.create
        call.return_value = completion({"figures": [deck_tests.REGION]})
        self.assertEqual(detect_regions(Image.new("RGB", (100, 100))), [deck_tests.REGION])
        call.return_value = completion({"figures": [{**deck_tests.REGION, "box_2d": [-1, 0, 5, 10]}]})
        with self.assertRaises(DeckError):
            detect_regions(Image.new("RGB", (100, 100)))

    @patch("backend.descriptions.image_description.genai.Client")
    @patch("backend.ai_provider.OpenAI")
    def test_errors_are_safe_and_never_fall_back_to_gemini(self, factory, gemini):
        for status, expected in [(401, "authentication"), (402, "credits"), (404, "privacy"), (429, "rate limit"), (500, "processing failed")]:
            error = RuntimeError("secret-key private-image")
            error.status_code = status
            factory.return_value.chat.completions.create.side_effect = error
            with self.assertRaisesRegex(DeckError, expected) as caught:
                describe_image(b"private-image")
            self.assertNotIn("secret-key", str(caught.exception))
        gemini.assert_not_called()

    @patch("backend.ai_provider.OpenAI")
    def test_incomplete_and_refused_responses_are_not_saved(self, factory):
        for response in [completion({}, finish="length"), completion({}, refusal="No"), completion({}), completion(None)]:
            factory.return_value.chat.completions.create.return_value = response
            with self.assertRaises(DeckError):
                describe_image(b"image")

    def test_explicit_selection_does_not_use_another_available_key(self):
        with patch.dict(os.environ, {"ACCESSFLOW_OPENROUTER_API_KEY": "", "GEMINI_API_KEY": "fake"}):
            self.assertFalse(is_configured())
            with self.assertRaises(AIProviderError):
                vision_json("prompt", b"image", "image/png", DESCRIPTION_SCHEMA, "description")
        with patch.dict(os.environ, {"AI_PROVIDER": "invalid"}):
            self.assertFalse(is_configured())

    def test_automatic_selection_prefers_openrouter(self):
        with patch.dict(os.environ, {"AI_PROVIDER": "", "GEMINI_API_KEY": "fake"}):
            self.assertEqual(selected_provider(), "openrouter")

    def test_optional_zdr_keeps_no_training_policy(self):
        with patch.dict(os.environ, {"OPENROUTER_REQUIRE_ZDR": "1"}):
            self.assertTrue(privacy_preferences()["zdr"])
            self.assertEqual(privacy_preferences()["data_collection"], "deny")


class PrivacyRouteTests(unittest.TestCase):
    @patch.dict(os.environ, {"AI_PROVIDER": "gemini", "GEMINI_API_KEY": "test-key",
                             "ACCESSFLOW_OPENROUTER_API_KEY": "unused-key",
                             "GEMINI_DECK_MODEL": "gemini-2.5-flash", "GEMINI_DESCRIPTION_MODEL": "gemini-2.5-flash"})
    @patch("backend.ai_provider.OpenAI")
    @patch("backend.pipeline.deck_detection.genai.Client")
    def test_gemini_restores_original_models_even_with_openrouter_key(self, gemini, openrouter):
        self.assertEqual(selected_provider(), "gemini")
        gemini.return_value.models.generate_content.return_value.text = json.dumps([deck_tests.REGION])
        self.assertEqual(detect_regions(Image.new("RGB", (20, 20))), [deck_tests.REGION])
        self.assertEqual(gemini.return_value.models.generate_content.call_args.kwargs["model"], "gemini-2.5-flash")
        gemini.return_value.models.generate_content.return_value.text = json.dumps({
            "alt_text": "Protein", "description": "Four levels", "transcribed_text": "Primary"})
        self.assertEqual(describe_image(b"test")["short_alt"], "Protein")
        self.assertEqual(gemini.return_value.models.generate_content.call_args.kwargs["model"], "gemini-2.5-flash")
        openrouter.assert_not_called()

    def test_public_policy_contains_no_credentials_and_follows_provider(self):
        from backend.app_factory import create_app
        with patch.dict(os.environ, {"DATABASE_URL": "sqlite:///:memory:", "AUTO_CREATE_TABLES": "1",
                                     "AI_PROVIDER": "openrouter", "ACCESSFLOW_OPENROUTER_API_KEY": "secret-key"}):
            app = create_app()
            response = app.test_client().get("/ai/privacy")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json["no_training_routing"])
            self.assertNotIn("secret-key", response.text)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            with patch.dict(os.environ, {"OPENROUTER_ACCOUNT_PRIVACY_CONFIRMED": "0"}):
                self.assertFalse(app.test_client().get("/ai/privacy").json["account_privacy_confirmed"])
            with patch.dict(os.environ, {"OPENROUTER_ACCOUNT_PRIVACY_CONFIRMED": "1"}):
                self.assertTrue(app.test_client().get("/ai/privacy").json["account_privacy_confirmed"])
            with patch.dict(os.environ, {"AI_PROVIDER": "gemini", "GEMINI_API_KEY": "fake"}):
                self.assertFalse(app.test_client().get("/ai/privacy").json["no_training_routing"])

    def test_deck_upload_accepts_only_openrouter_key(self):
        from backend.app_factory import create_app
        with patch.dict(os.environ, {"AUTH_MODE": "dev", "DATABASE_URL": "sqlite:///:memory:",
                                     "AUTO_CREATE_TABLES": "1", "AI_PROVIDER": "openrouter",
                                     "GEMINI_API_KEY": "", "ACCESSFLOW_OPENROUTER_API_KEY": "fake"}):
            app = create_app()
            response = app.test_client().post("/decks", data={"file": (io.BytesIO(deck_tests.pdf_bytes()), "slides.pdf")})
            self.assertEqual(response.status_code, 202)
