"""Deck tests use a fresh in-memory DB and fake AI/OCR; no credentials or network."""

import io
import json
import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("AUTH_MODE", "dev")

import pypdfium2 as pdfium
from PIL import Image

from backend.app_factory import create_app
from backend.db import db
from backend.jobs.decks import process_deck
from backend.jobs.worker import process_job
from backend.models import DeckDiagram, Flowchart, Job, SlideDeck, StemImage
from backend.pipeline.deck_detection import (
    DeckError,
    crop_region,
    detect_regions,
    inspect_pdf,
    embedded_image_boxes,
    refine_regions,
    validate_regions,
)

DESCRIPTION = {"short_alt": "Antibodies bind antigens.", "summary": "Antibodies bind antigens on the plate.\n\n## Transcribed text\n\nAntibodies"}
REGION = {"name": "Example diagram", "kind": "flowchart", "box_2d": [100, 100, 900, 900]}


def pdf_bytes(pages=1):
    output = io.BytesIO()
    with pdfium.PdfDocument.new() as document:
        for _ in range(pages):
            document.new_page(640, 360).close()
        document.save(output)
    return output.getvalue()


class DetectionTests(unittest.TestCase):
    def test_pdf_validation(self):
        self.assertEqual(inspect_pdf(pdf_bytes(2)), 2)
        for data in (b"", b"not pdf", b"%PDF-broken", pdf_bytes(21)):
            with self.assertRaises(DeckError):
                inspect_pdf(data)

    def test_bounds_and_duplicates(self):
        self.assertEqual(len(validate_regions([REGION, REGION])), 1)
        self.assertEqual(validate_regions([]), [])
        for box in (
            [900, 0, 100, 2],
            [0, -1, 100, 100],
            [0, 0, 0, 5],
            [0, 0, float("nan"), 5],
            [False, 0, 2, 5],
            [0, 1],
        ):
            with self.assertRaises(DeckError):
                validate_regions([{**REGION, "box_2d": box}])
        with self.assertRaises(DeckError):
            validate_regions({"diagrams": []})

    def test_crop_preserves_pixels_and_coordinate_order(self):
        image = Image.new("RGB", (200, 100), (12, 34, 56))
        crop = Image.open(io.BytesIO(crop_region(image, [100, 200, 500, 800])))
        self.assertEqual(crop.size, (132, 52))
        self.assertEqual(crop.getpixel((5, 5)), (12, 34, 56))
        self.assertEqual(
            Image.open(io.BytesIO(crop_region(image, [0, 0, 1000, 1000]))).size, image.size
        )

    def test_embedded_image_boundary_refinement(self):
        self.assertEqual(embedded_image_boxes(pdf_bytes(), 0), [])
        image_box = [100, 100, 900, 900]
        partial = {**REGION, "box_2d": [150, 200, 800, 800]}
        self.assertEqual(refine_regions([partial], [image_box])[0]["box_2d"], image_box)
        self.assertEqual(refine_regions([partial], []), [partial])
        # Two figures inside one raster image must not become the same crop.
        separate = [
            {**REGION, "box_2d": [100, 100, 900, 500]},
            {**REGION, "box_2d": [100, 500, 900, 900]},
        ]
        self.assertEqual(refine_regions(separate, [image_box]), separate)

    @patch.dict(os.environ, {"GEMINI_API_KEY": "fake"})
    @patch("backend.pipeline.deck_detection.genai.Client")
    def test_sdk_structured_response(self, client):
        client.return_value.models.generate_content.return_value.text = json.dumps([REGION])
        self.assertEqual(detect_regions(Image.new("RGB", (20, 20))), [REGION])
        options = client.return_value.models.generate_content.call_args.kwargs
        self.assertEqual(options["config"].response_mime_type, "application/json")
        self.assertEqual(options["config"].thinking_config.thinking_budget, 0)
        client.return_value.models.generate_content.side_effect = RuntimeError("secret-key")
        with self.assertRaises(DeckError) as raised:
            detect_regions(Image.new("RGB", (20, 20)))
        self.assertNotIn("secret-key", str(raised.exception))
        quota_error = RuntimeError("secret-key")
        quota_error.code = 429
        client.return_value.models.generate_content.side_effect = quota_error
        with self.assertRaisesRegex(DeckError, "quota or rate limit"):
            detect_regions(Image.new("RGB", (20, 20)))


class DeckRouteTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(
            os.environ,
            {
                "DATABASE_URL": "sqlite:///:memory:",
                "AUTO_CREATE_TABLES": "1",
                "GEMINI_API_KEY": "fake",
            },
        )
        self.env.start()
        self.app = create_app()
        self.context = self.app.app_context()
        self.context.push()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        self.context.pop()
        self.env.stop()

    def upload(self, count=1):
        response = self.client.post(
            "/decks", data={"file": (io.BytesIO(pdf_bytes(count)), "test.pdf")}
        )
        self.assertEqual(response.status_code, 202, response.get_json())
        return response.get_json()["id"]

    def test_upload_validation(self):
        self.assertEqual(self.client.post("/decks").status_code, 400)
        response = self.client.post("/decks", data={"file": (io.BytesIO(b"fake"), "slides.pdf")})
        self.assertEqual(response.status_code, 400)
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertEqual(
                self.client.post(
                    "/decks", data={"file": (io.BytesIO(pdf_bytes()), "x.pdf")}
                ).status_code,
                503,
            )

    @patch("backend.jobs.decks.describe_image", return_value=DESCRIPTION)
    @patch("backend.jobs.decks.detect_regions", return_value=[REGION])
    def test_review_adjust_exclude_add_save_and_generate(self, detect, describe):
        deck_id = self.upload(2)
        deck = db.session.get(SlideDeck, deck_id)
        job = db.session.get(Job, deck.job_id)
        process_job(job)
        self.assertEqual(job.status, "done")
        describe.assert_not_called()
        self.assertEqual(Flowchart.query.count(), 0)
        self.assertIsNotNone(deck.pdf_data)
        self.assertEqual(self.client.get(f"/decks/{deck_id}/slides/1/image").status_code, 200)
        result = self.client.get(f"/decks/{deck_id}").get_json()
        items = [{key: item[key] for key in ("id", "page_number", "box", "title", "selected")} for item in result["items"]]
        items[0]["box"] = [0, 0, 500, 500]
        items[1]["selected"] = False
        items.append({"page_number": 2, "box": [200, 200, 800, 800], "title": "Manual biology diagram", "selected": True})
        endpoint = f"/decks/{deck_id}/review"
        self.assertEqual(self.client.post(endpoint, json={"revision": 0, "items": items}).status_code, 200)
        describe.assert_not_called()
        db.session.expire_all()
        saved = self.client.get(f"/decks/{deck_id}").get_json()
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["items"][0]["box"], [0, 0, 500, 500])
        self.assertEqual(saved["items"][1]["status"], "excluded")
        self.assertEqual(self.client.post(endpoint, json={"revision": 0, "items": items}).status_code, 409)
        items = [{key: item[key] for key in ("id", "page_number", "box", "title", "selected")} for item in saved["items"]]
        self.assertEqual(self.client.post(endpoint, json={"revision": 1, "items": items, "generate": True}).status_code, 202)
        self.assertEqual(self.client.post(endpoint, json={"revision": 1, "items": items, "generate": True}).status_code, 409)
        db.session.expire_all()
        process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(describe.call_count, 2)
        self.assertEqual(detect.call_count, 2)
        self.assertEqual(Flowchart.query.count(), 2)
        first_bytes = describe.call_args_list[0].args[0]
        self.assertEqual(Image.open(io.BytesIO(first_bytes)).size, (640, 360))
        self.assertIsNone(deck.pdf_data)
        self.assertEqual(self.client.get(f"/decks/{deck_id}/slides/1/image").status_code, 410)
        finished = self.client.get(f"/decks/{deck_id}").get_json()
        self.assertEqual([item["status"] for item in finished["items"]], ["ready", "excluded", "ready"])
        for item in finished["items"]:
            if item["selected"]:
                self.assertEqual(self.client.get(item["public_path"]).status_code, 200)

    @patch("backend.jobs.decks.detect_regions", return_value=[])
    def test_empty_detection_can_add_and_review_rejects_bad_bounds(self, _detect):
        deck_id = self.upload()
        job = db.session.get(Job, db.session.get(SlideDeck, deck_id).job_id)
        process_job(job)
        endpoint = f"/decks/{deck_id}/review"
        item = {"page_number": 1, "title": "Added", "box": [0, 0, 1000, 1000], "selected": True}
        self.assertEqual(self.client.post(endpoint, json={"revision": 0, "items": [], "generate": True}).status_code, 400)
        for patch_data in ({"box": [0, -1, 100, 100]}, {"box": [0, 0, 1, 1]}, {"page_number": 2}, {"selected": "yes"}, {"id": "foreign"}):
            self.assertEqual(self.client.post(endpoint, json={"revision": 0, "items": [{**item, **patch_data}]}).status_code, 400)
        self.assertEqual(self.client.post(endpoint, json={"revision": 0, "items": [item]}).status_code, 200)
        db.session.get(SlideDeck, deck_id).owner_id = "different-owner"
        db.session.commit()
        self.assertEqual(self.client.get(f"/decks/{deck_id}/slides/1/image").status_code, 404)
        self.assertEqual(self.client.post(endpoint, json={"revision": 1, "items": []}).status_code, 404)

    def review_items(self, deck_id):
        result = self.client.get(f"/decks/{deck_id}").get_json()
        return [{key: item[key] for key in ("id", "page_number", "box", "title", "selected")} for item in result["items"]]

    @patch("backend.jobs.decks.describe_image", return_value=DESCRIPTION)
    @patch("backend.jobs.decks.detect_regions")
    def test_partial_failure_allows_manual_review_and_generation(self, detect, describe):
        deck_id = self.upload(2)
        deck = db.session.get(SlideDeck, deck_id)
        detect.side_effect = [[REGION], DeckError("Invalid coordinates")]
        process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(self.client.get(f"/decks/{deck_id}/slides/2/image").status_code, 200)
        items = self.review_items(deck_id)
        items[0]["box"] = [50, 50, 950, 950]
        endpoint = f"/decks/{deck_id}/review"
        # Successful slides can be saved while another slide remains failed.
        self.assertEqual(self.client.post(endpoint, json={"revision": 0, "items": items}).status_code, 200)
        self.assertEqual(self.review_items(deck_id)[0]["box"], items[0]["box"])
        items.append({"page_number": 2, "box": [100, 100, 900, 900], "title": "Manual", "selected": True})
        body = {"revision": 1, "items": items, "generate": True}
        self.assertEqual(self.client.post(endpoint, json=body).status_code, 409)
        self.assertEqual(self.client.post(endpoint, json={**body, "reviewed_pages": [2]}).status_code, 202)
        db.session.expire_all()
        process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(detect.call_count, 2)  # Never re-detect a manually reviewed slide.
        self.assertEqual(describe.call_count, 2)
        self.assertEqual(Flowchart.query.count(), 2)
        self.assertTrue(json.loads(deck.pages_json)[1]["manual_review"])

    @patch("backend.jobs.decks.detect_regions")
    def test_retry_one_failed_slide_preserves_saved_crops(self, detect):
        deck_id = self.upload(3)
        deck = db.session.get(SlideDeck, deck_id)
        detect.side_effect = [[REGION], DeckError("failed"), DeckError("failed")]
        process_job(db.session.get(Job, deck.job_id))
        items = self.review_items(deck_id)
        items[0]["title"] = "User edit"
        items.append({"page_number": 2, "box": REGION["box_2d"], "title": "Manual", "selected": True})
        body = {"revision": 0, "items": items, "retry_page": 2}
        endpoint = f"/decks/{deck_id}/review"
        for patch_data in ({"retry_page": 1}, {"retry_page": True}, {"reviewed_pages": [True]},
                           {"reviewed_pages": [4]}, {"reviewed_pages": [2]}, {"generate": True}):
            self.assertEqual(self.client.post(endpoint, json={**body, **patch_data}).status_code, 400)
        self.assertEqual(self.client.post(endpoint, json=body).status_code, 202)
        self.assertEqual(self.client.post(endpoint, json=body).status_code, 409)
        db.session.expire_all()
        detect.side_effect = [[REGION]]  # Matches the saved manual crop; do not duplicate it.
        process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(detect.call_count, 4)
        result = self.client.get(f"/decks/{deck_id}").get_json()
        self.assertEqual([page["status"] for page in result["pages"]], ["done", "done", "failed"])
        self.assertEqual([item["title"] for item in result["items"]], ["User edit", "Manual"])
        self.assertEqual(Flowchart.query.count(), 0)
        # A whole-deck retry must clear the earlier single-slide target.
        self.assertEqual(self.client.post(f"/decks/{deck_id}/retry").status_code, 200)
        db.session.expire_all()
        detect.side_effect = [[]]
        process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(detect.call_count, 5)
        self.assertTrue(all(p["status"] == "done" for p in json.loads(deck.pages_json)))

    @patch("backend.jobs.decks.describe_image", return_value=DESCRIPTION)
    @patch("backend.jobs.decks.detect_regions")
    def test_failed_slide_can_be_explicitly_reviewed_without_diagrams(self, detect, describe):
        deck_id = self.upload(2)
        deck = db.session.get(SlideDeck, deck_id)
        detect.side_effect = [[REGION], DeckError("failed")]
        process_job(db.session.get(Job, deck.job_id))
        response = self.client.post(f"/decks/{deck_id}/review", json={
            "revision": 0, "items": self.review_items(deck_id), "reviewed_pages": [2], "generate": True})
        self.assertEqual(response.status_code, 202)
        db.session.expire_all()
        process_job(db.session.get(Job, deck.job_id))
        self.assertEqual(describe.call_count, 1)
        self.assertEqual(detect.call_count, 2)

    @patch("backend.jobs.decks.detect_regions", return_value=[REGION])
    def test_worker_publishes_descriptions_without_a_browser(self, detect):
        deck_id = self.upload()
        reader = Mock(return_value=DESCRIPTION)
        process_deck(deck_id, reader)
        result = self.client.get(f"/decks/{deck_id}").get_json()
        item = result["items"][0]
        self.assertEqual(item["status"], "ready")
        self.assertTrue(item["public_path"])
        self.assertEqual(item["short_alt"], DESCRIPTION["short_alt"])
        self.assertEqual(item["summary"], DESCRIPTION["summary"])
        self.assertIsNone(db.session.get(SlideDeck, deck_id).pdf_data)
        endpoint = f"/decks/{deck_id}/diagrams/{item['id']}/finalize"
        self.assertEqual(self.client.post(endpoint, json={}).status_code, 200)
        self.assertEqual(
            self.client.post(
                endpoint, json={"short_alt": "A start node.", "summary": "## Structure\nOne node."}
            ).status_code,
            200,
        )
        record = Flowchart.query.one()
        slug = record.public_slug
        self.assertTrue(record.image_public)
        self.assertEqual(json.loads(record.json_data), {"nodes": [], "edges": [], "description_mode": "asu"})
        self.assertEqual(record.visibility, "private")
        public = self.client.get(f"/p/{slug}")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.get_json()["summary"], DESCRIPTION["summary"])
        self.assertEqual(self.client.get(f"/p/{slug}/image").status_code, 200)
        self.assertFalse(self.client.get("/repo").get_json())
        record.summary = "Instructor edit"
        db.session.commit()
        self.client.post(endpoint, json={"short_alt": "overwrite", "summary": "overwrite"})
        process_deck(deck_id, reader)
        db.session.expire_all()
        self.assertEqual(Flowchart.query.one().summary, "Instructor edit")
        self.assertEqual(Flowchart.query.one().public_slug, slug)
        self.assertEqual(StemImage.query.count(), 1)
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(detect.call_count, 1)

    @patch("backend.jobs.decks.detect_regions")
    def test_multiple_diagrams_keep_slide_and_position(self, detect):
        deck_id = self.upload(2)
        detect.side_effect = [
            [
                {**REGION, "box_2d": [100, 100, 900, 450]},
                {**REGION, "name": "Second figure", "box_2d": [100, 550, 900, 900]},
            ],
            [],
        ]
        process_deck(deck_id, Mock(return_value=DESCRIPTION))
        result = self.client.get(f"/decks/{deck_id}").get_json()
        self.assertEqual(
            [(item["page_number"], item["position"]) for item in result["items"]],
            [(1, 1), (1, 2)],
        )
        self.assertEqual(
            result["pages"], [{"status": "done", "count": 2}, {"status": "done", "count": 0}]
        )
        self.assertEqual(Flowchart.query.count(), 2)
        self.assertEqual(StemImage.query.count(), 2)

    @patch("backend.jobs.decks.detect_regions")
    def test_partial_failure_and_retry_without_duplicate_crops(self, detect):
        deck_id = self.upload(2)
        detect.side_effect = [[REGION], DeckError("Temporary detection failure")]
        reader = Mock(side_effect=RuntimeError("private detail"))
        process_deck(deck_id, reader)
        result = self.client.get(f"/decks/{deck_id}").get_json()
        self.assertEqual(result["pages"][1]["status"], "failed")
        self.assertNotIn("private detail", result["items"][0]["error"])
        detect.side_effect = [[]]
        reader.side_effect = None
        reader.return_value = DESCRIPTION
        process_deck(deck_id, reader)
        self.assertEqual(DeckDiagram.query.count(), 1)
        self.assertEqual(StemImage.query.count(), 1)
        self.assertEqual(Flowchart.query.count(), 1)
        self.assertEqual(json.loads(db.session.get(SlideDeck, deck_id).pages_json)[1]["count"], 0)

    @patch("backend.jobs.decks.detect_regions", return_value=[REGION])
    def test_owner_isolation_and_retry_claim(self, _detect):
        deck_id = self.upload()
        process_deck(deck_id, Mock(return_value=DESCRIPTION))
        item_id = DeckDiagram.query.one().id
        deck = db.session.get(SlideDeck, deck_id)
        job = db.session.get(Job, deck.job_id)
        self.assertEqual(self.client.post(f"/decks/{deck_id}/retry").status_code, 409)
        job.status = "done"
        db.session.commit()
        self.assertEqual(self.client.post(f"/decks/{deck_id}/retry").status_code, 200)
        self.assertEqual(self.client.post(f"/decks/{deck_id}/retry").status_code, 409)
        deck.owner_id = "another-user"
        db.session.commit()
        self.assertEqual(self.client.get("/decks").get_json(), [])
        for endpoint in (f"/decks/{deck_id}", f"/decks/{deck_id}/diagrams/{item_id}/image"):
            self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(
            self.client.post(f"/decks/{deck_id}/diagrams/{item_id}/finalize", json={}).status_code,
            404,
        )


if __name__ == "__main__":
    unittest.main()
