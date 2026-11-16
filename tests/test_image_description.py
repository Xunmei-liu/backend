import base64
import json
import os
import unittest
from unittest.mock import Mock, patch

from backend.descriptions.image_description import ASU_PROMPT, describe_image
from backend.pipeline.deck_detection import DeckError


class ImageDescriptionTests(unittest.TestCase):
    @patch.dict(os.environ, {"GEMINI_API_KEY": "fake"})
    @patch("backend.descriptions.image_description.genai.Client")
    def test_sends_image_and_original_prompt_and_keeps_transcription(self, client):
        client.return_value.models.generate_content.return_value.text = json.dumps({
            "alt_text": "Protein structure levels.",
            "description": "Four levels of protein structure.",
            "transcribed_text": "Primary\nSecondary",
        })
        result = describe_image(b"image-bytes")
        self.assertEqual(result["short_alt"], "Protein structure levels.")
        self.assertIn("## Transcribed text\n\nPrimary\nSecondary", result["summary"])
        kwargs = client.return_value.models.generate_content.call_args.kwargs
        self.assertEqual(kwargs["contents"][0], ASU_PROMPT)
        self.assertEqual(kwargs["contents"][1].inline_data.data, b"image-bytes")
        self.assertEqual(kwargs["config"].response_mime_type, "application/json")
        client.return_value.close.assert_called_once()

    @patch.dict(os.environ, {"GEMINI_API_KEY": "fake"})
    @patch("backend.descriptions.image_description.genai.Client")
    def test_rejects_missing_or_empty_descriptions(self, client):
        for output in ("null", "{}", '{"alt_text":"", "description":"x", "transcribed_text":""}'):
            client.return_value.models.generate_content.return_value.text = output
            with self.assertRaises(DeckError):
                describe_image(b"image")

    @patch.dict(os.environ, {"GEMINI_API_KEY": "fake"})
    @patch("backend.descriptions.image_description.genai.Client")
    def test_provider_errors_do_not_expose_secrets(self, client):
        client.return_value.models.generate_content.side_effect = RuntimeError("private-api-key")
        with self.assertRaises(DeckError) as caught:
            describe_image(b"image")
        self.assertNotIn("private-api-key", str(caught.exception))

    @patch("backend.jobs.worker.complete_job")
    @patch("backend.jobs.worker.describe_image")
    def test_single_upload_returns_descriptions_without_graph_extraction(self, describe, complete):
        from backend.jobs.worker import process_upload_job
        describe.return_value = {"short_alt": "Biology diagram.", "summary": "Description."}
        job = Mock()
        process_upload_job(job, {"image_b64": base64.b64encode(b"image").decode(), "image_mime": "image/png"})
        result = complete.call_args.args[1]
        self.assertEqual(result["mermaid_json"]["description_mode"], "asu")
        self.assertEqual(result["mermaid_json"]["nodes"], [])
        self.assertEqual(result["short_alt"], "Biology diagram.")
        describe.assert_called_once_with(b"image", "image/png")
