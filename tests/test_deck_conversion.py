"""PPTX validation, conversion lifecycle, and upload integration without network."""

import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch
import zipfile

from backend.pipeline.deck_conversion import (
    PPTX_CONTENT_TYPE, PRESENTATION_NS, convert_pptx_to_pdf, inspect_pptx, inspect_upload,
    libreoffice_binary, sandbox_command,
)
from backend.pipeline.deck_detection import DeckError
from tests import test_decks as deck_tests
from tests.test_decks import REGION, pdf_bytes
from backend.db import db
from backend.jobs.worker import process_job, run_job_inline
from backend.models import Job, SlideDeck


def pptx_bytes(pages=1, extra=None):
    parts = {
        "[Content_Types].xml": f'<Types><Override PartName="/ppt/presentation.xml" ContentType="{PPTX_CONTENT_TYPE}"/></Types>',
        "ppt/presentation.xml": f'<p:presentation xmlns:p="{PRESENTATION_NS}"><p:sldIdLst>'
            + ''.join(f'<p:sldId id="{i + 256}"/>' for i in range(pages))
            + '</p:sldIdLst></p:presentation>',
    }
    parts.update(extra or {})
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
    return output.getvalue()


class PackageTests(unittest.TestCase):
    def test_unavailable_converter_or_sandbox_fails_closed(self):
        with patch.dict(os.environ, {"LIBREOFFICE_BIN": "/missing/soffice"}), self.assertRaises(DeckError):
            libreoffice_binary()
        with patch("backend.pipeline.deck_conversion.sys.platform", "unsupported"), self.assertRaises(DeckError):
            sandbox_command(["/usr/bin/soffice"], Path("/tmp/test"))

    def test_linux_sandbox_has_no_network_or_application_mount(self):
        with patch("backend.pipeline.deck_conversion.sys.platform", "linux"), \
             patch("backend.pipeline.deck_conversion.shutil.which", return_value="/usr/bin/bwrap"):
            args = sandbox_command(["/usr/bin/soffice"], Path("/tmp/test"))
        self.assertIn("--unshare-all", args)
        self.assertNotIn("/app", args)
        self.assertNotIn("/etc/secrets", args)

    def test_supported_files_and_slide_limits(self):
        self.assertEqual(inspect_upload(pptx_bytes(3), "SLIDES.PPTX"), ("pptx", 3))
        self.assertEqual(inspect_upload(pdf_bytes(2), "slides.pdf"), ("pdf", 2))
        for data, name in [(b"bad", "slides.pptx"), (pptx_bytes(), "slides.pdf"),
                           (pdf_bytes(), "slides.pptx"), (pptx_bytes(), "slides.ppt"),
                           (pptx_bytes(0), "slides.pptx"), (pptx_bytes(21), "slides.pptx")]:
            with self.subTest(name=name), self.assertRaises(DeckError):
                inspect_upload(data, name)

    def test_rejects_unsafe_packages(self):
        invalid_parts = [
            {"../outside": "bad"}, {"/absolute": "bad"},
            {"ppt/vbaProject.bin": "bad"},
            {"ppt/activeX/control.bin": "bad"},
            {"ppt/slides/_rels/slide1.xml.rels": '<Relationships><Relationship Type="image" TargetMode="External" Target="file:///etc/passwd"/></Relationships>'},
            {"bad.xml": '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><x>&e;</x>'},
            {"[Content_Types].xml": '<Types/>'},
        ]
        for extra in invalid_parts:
            with self.subTest(extra=list(extra)), self.assertRaises(DeckError):
                inspect_pptx(pptx_bytes(extra=extra))
        with patch("backend.pipeline.deck_conversion.MAX_EXPANDED_BYTES", 10), self.assertRaises(DeckError):
            inspect_pptx(pptx_bytes())

    def test_plain_hyperlinks_are_allowed(self):
        self.assertEqual(inspect_pptx(pptx_bytes(extra={"ppt/_rels/presentation.xml.rels":
            '<Relationships><Relationship Type="http://example/hyperlink" TargetMode="External" Target="https://example.org"/></Relationships>'})), 1)


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.binary = patch("backend.pipeline.deck_conversion.libreoffice_binary", return_value="/usr/bin/soffice")
        self.sandbox = patch("backend.pipeline.deck_conversion.sandbox_command", side_effect=lambda command, directory: command)
        self.kill = patch("backend.pipeline.deck_conversion.os.killpg")
        for patcher in (self.binary, self.sandbox, self.kill):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_success_uses_private_profile_scrubbed_environment_and_cleanup(self):
        process = Mock(pid=123, returncode=0)
        paths = []

        def launch(args, **kwargs):
            directory = Path(kwargs["cwd"])
            paths.append(directory)
            (directory / "output" / "slides.pdf").write_bytes(pdf_bytes())
            self.assertNotIn("GEMINI_API_KEY", kwargs["env"])
            self.assertNotIn("DATABASE_URL", kwargs["env"])
            self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(any(a.startswith("-env:UserInstallation=file:") for a in args))
            return process

        with patch("backend.pipeline.deck_conversion.subprocess.Popen", side_effect=launch):
            self.assertTrue(convert_pptx_to_pdf(pptx_bytes()).startswith(b"%PDF-"))
        self.assertFalse(paths[0].exists())

    def test_timeout_kills_descendants(self):
        process = Mock(pid=123, returncode=-9)
        process.wait.side_effect = [subprocess.TimeoutExpired("soffice", 120), None]
        with patch("backend.pipeline.deck_conversion.subprocess.Popen", return_value=process), \
             patch("backend.pipeline.deck_conversion.os.killpg") as kill, \
             self.assertRaisesRegex(DeckError, "timed out"):
            convert_pptx_to_pdf(pptx_bytes())
        kill.assert_called_once()

    def test_zero_exit_without_pdf_is_failure(self):
        with patch("backend.pipeline.deck_conversion.subprocess.Popen", return_value=Mock(pid=123, returncode=0)), \
             self.assertRaisesRegex(DeckError, "conversion failed"):
            convert_pptx_to_pdf(pptx_bytes())

    def test_wrong_page_count_is_rejected(self):
        def launch(args, **kwargs):
            (Path(kwargs["cwd"]) / "output" / "slides.pdf").write_bytes(pdf_bytes(2))
            return Mock(pid=123, returncode=0)
        with patch("backend.pipeline.deck_conversion.subprocess.Popen", side_effect=launch), \
             self.assertRaisesRegex(DeckError, "Some slides"):
            convert_pptx_to_pdf(pptx_bytes())


class PowerPointRouteTests(unittest.TestCase):
    setUp = deck_tests.DeckRouteTests.setUp
    tearDown = deck_tests.DeckRouteTests.tearDown

    def upload_pptx(self):
        response = self.client.post("/decks", data={"file": (io.BytesIO(pptx_bytes()), "test.pptx")})
        self.assertEqual(response.status_code, 202, response.get_json())
        return db.session.get(SlideDeck, response.get_json()["id"])

    @patch("backend.jobs.decks.convert_pptx_to_pdf", return_value=pdf_bytes())
    @patch("backend.jobs.decks.detect_regions", return_value=[REGION])
    def test_queue_convert_review_and_retry_without_reconversion(self, detect, convert):
        deck = self.upload_pptx()
        convert.assert_not_called()
        self.assertIsNone(deck.pdf_data)
        self.assertIsNotNone(deck.source_data)
        self.assertEqual(self.client.get(f"/decks/{deck.id}/slides/1/image").status_code, 409)
        result = self.client.get(f"/decks/{deck.id}").get_json()
        self.assertEqual(result["conversion_status"], "queued")
        process_job(db.session.get(Job, deck.job_id))
        self.assertIsNone(deck.source_data)
        self.assertEqual(deck.conversion_status, "ready")
        self.assertEqual(self.client.get(f"/decks/{deck.id}/slides/1/image").status_code, 200)
        self.assertEqual(self.client.get(f"/decks/{deck.id}").get_json()["items"][0]["status"], "review")
        self.client.post(f"/decks/{deck.id}/retry")
        process_job(db.session.get(Job, deck.job_id))
        convert.assert_called_once()
        detect.assert_called_once()

    @patch("backend.jobs.decks.detect_regions", return_value=[])
    def test_failure_retains_source_and_retry_recovers(self, detect):
        deck = self.upload_pptx()
        with patch("backend.jobs.decks.convert_pptx_to_pdf", side_effect=DeckError("Conversion timed out.")):
            run_job_inline(db.session.get(Job, deck.job_id))
        self.assertIsNotNone(deck.source_data)
        result = self.client.get(f"/decks/{deck.id}").get_json()
        self.assertEqual(result["conversion_status"], "failed")
        self.assertEqual(result["error"], "Conversion timed out.")
        detect.assert_not_called()
        self.assertEqual(self.client.post(f"/decks/{deck.id}/retry").status_code, 200)
        with patch("backend.jobs.decks.convert_pptx_to_pdf", return_value=pdf_bytes()):
            process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(deck.conversion_status, "ready")
        self.assertIsNone(deck.conversion_error)

    def test_private_upload_and_validation(self):
        self.assertEqual(self.client.post("/decks", data={"file": (io.BytesIO(b"bad"), "x.pptx")}).status_code, 400)
        deck = self.upload_pptx()
        with patch("backend.auth._identify", return_value=("another-user", "other@example.org")):
            self.assertEqual(self.client.get(f"/decks/{deck.id}").status_code, 404)
            self.assertEqual(self.client.post(f"/decks/{deck.id}/retry").status_code, 404)


if __name__ == "__main__":
    unittest.main()
