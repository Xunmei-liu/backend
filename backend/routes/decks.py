"""Owner-only PDF/PPTX uploads; finished diagrams reuse existing public routes."""

import datetime
import io
import json
import math
import os
import uuid

from flask import Blueprint, Request, g, jsonify, request

from backend.auth import require_auth
from backend.db import db
from backend.image_store import get_store, to_data_url
from backend.models import DeckDiagram, Flowchart, Job, SlideDeck
from backend.pipeline.deck_detection import DeckError, MAX_PDF_BYTES, MAX_REGIONS, render_slide
from backend.pipeline.deck_conversion import inspect_upload
from backend.ai_provider import is_configured

decks_bp = Blueprint("decks", __name__)


class DeckUploadRequest(Request):
    """Per-route body limits, including Flask 3.0 where this property has no setter."""

    @property
    def max_content_length(self):
        if self.path == "/decks" and self.method == "POST":
            return MAX_PDF_BYTES + 1024 * 1024
        if self.path.startswith("/decks/") and self.path.endswith(("/finalize", "/review")):
            return 1024 * 1024
        return super().max_content_length


def owned_deck(deck_id):
    return SlideDeck.query.filter_by(id=deck_id, owner_id=g.user_id).first_or_404()


def owned_item(deck_id, item_id):
    deck = owned_deck(deck_id)
    item = DeckDiagram.query.filter_by(id=item_id, deck_id=deck.id).first_or_404()
    return deck, item


@decks_bp.post("/decks")
@require_auth
def upload_deck():
    upload = request.files.get("file")
    if not upload:
        return jsonify(error="Choose a PDF or PPTX slide deck."), 400
    if not is_configured():
        return jsonify(error="The server needs an API key for the selected AI provider before accepting slide decks."), 503
    data = upload.read(MAX_PDF_BYTES + 1)
    try:
        source_type, count = inspect_upload(data, upload.filename or "")
    except DeckError as exc:
        return jsonify(error=str(exc)), 400
    deck = SlideDeck(
        id=str(uuid.uuid4()),
        owner_id=g.user_id,
        filename=os.path.basename(upload.filename or "slides.pdf")[:255],
        pdf_data=data if source_type == "pdf" else None,
        source_type=source_type,
        source_data=data if source_type == "pptx" else None,
        conversion_status="queued" if source_type == "pptx" else "ready",
        page_count=count,
        pages_json=json.dumps([{"status": "pending"} for _ in range(count)]),
    )
    job = Job(type="process_deck", payload=json.dumps({"deck_id": deck.id, "phase": "detect", "revision": 0}), owner_id=g.user_id)
    db.session.add_all([deck, job])
    db.session.flush()
    deck.job_id = job.id
    db.session.commit()
    # Always queue: rendering an entire deck must not block an HTTP request.
    return jsonify(id=deck.id), 202


@decks_bp.get("/decks")
@require_auth
def list_decks():
    decks = (
        SlideDeck.query.filter_by(owner_id=g.user_id)
        .order_by(SlideDeck.created_at.desc())
        .limit(30)
    )
    return jsonify(
        [{"id": d.id, "filename": d.filename, "page_count": d.page_count} for d in decks]
    )


@decks_bp.get("/decks/<deck_id>")
@require_auth
def get_deck(deck_id):
    deck = owned_deck(deck_id)
    job = db.session.get(Job, deck.job_id)
    payload = json.loads(job.payload) if job else {}
    items = (
        DeckDiagram.query.filter_by(deck_id=deck.id)
        .order_by(DeckDiagram.page_number, DeckDiagram.position)
        .all()
    )
    results = []
    for item in items:
        record = (
            Flowchart.query.filter_by(
                flowchart_id=item.flowchart_id, owner_id=g.user_id, deleted_at=None
            ).first()
            if item.flowchart_id
            else None
        )
        results.append(
            {
                "id": item.id,
                "page_number": item.page_number,
                "position": item.position,
                "title": record.title if record and record.title else item.title,
                "kind": item.kind,
                "box": json.loads(item.box_json),
                "selected": item.status != "excluded",
                "status": item.status,
                "error": item.error,
                "short_alt": record.short_alt if record else None,
                "summary": record.summary if record else None,
                "flowchart_id": record.flowchart_id if record else None,
                "public_path": (
                    f"/p/{record.public_slug}" if record and record.is_published else None
                ),
                "graph": (
                    json.loads(record.json_data)
                    if record and item.status == "awaiting_description"
                    else None
                ),
            }
        )
    return jsonify(
        id=deck.id,
        filename=deck.filename,
        page_count=deck.page_count,
        pages=json.loads(deck.pages_json),
        items=results,
        job_status=job.status if job else "failed",
        phase=payload.get("phase", "legacy"),
        revision=payload.get("revision", 0),
        source_type=deck.source_type,
        conversion_status=deck.conversion_status,
        error=(deck.conversion_error or "Processing stopped. Retry the deck.") if not job or job.status == "failed" else None,
    )


@decks_bp.get("/decks/<deck_id>/diagrams/<item_id>/image")
@require_auth
def get_crop(deck_id, item_id):
    deck, item = owned_item(deck_id, item_id)
    stored = get_store().get(item.image_id, deck.owner_id)
    if not stored:
        return jsonify(error="Image not found."), 404
    response = jsonify(image_data_url=to_data_url(*stored))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@decks_bp.get("/decks/<deck_id>/slides/<int:page_number>/image")
@require_auth
def get_slide_image(deck_id, page_number):
    deck = owned_deck(deck_id)
    if not 1 <= page_number <= deck.page_count:
        return jsonify(error="Slide not found."), 404
    if not deck.pdf_data:
        if deck.conversion_status != "ready":
            return jsonify(error="The PowerPoint is not ready for preview yet."), 409
        return jsonify(error="The source PDF was removed after crop confirmation."), 410
    image = render_slide(deck.pdf_data, page_number - 1)
    try:
        output = io.BytesIO()
        image.save(output, format="PNG")
        response = jsonify(image_data_url=to_data_url(output.getvalue(), "image/png"))
        response.headers["Cache-Control"] = "private, no-store"
        return response
    finally:
        image.close()


@decks_bp.post("/decks/<deck_id>/review")
@require_auth
def save_review(deck_id):
    deck = owned_deck(deck_id)
    job = db.session.get(Job, deck.job_id)
    payload = json.loads(job.payload) if job else {}
    if not job or job.status not in ("done", "failed") or payload.get("phase") != "detect":
        return jsonify(error="Wait for detection to finish before reviewing crops."), 409
    if not deck.pdf_data or deck.conversion_status != "ready":
        return jsonify(error="The source slides are not ready for review."), 409
    pages = json.loads(deck.pages_json)
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        return jsonify(error="Provide the diagram selections."), 400
    if body.get("revision") != payload.get("revision", 0):
        return jsonify(error="This review changed in another tab. Reload before editing."), 409
    generate = body.get("generate", False)
    if not isinstance(generate, bool) or len(body["items"]) > deck.page_count * MAX_REGIONS:
        return jsonify(error="Invalid review request."), 400
    reviewed = body.get("reviewed_pages", [])
    retry_page = body.get("retry_page")
    if (not isinstance(reviewed, list)
            or any(type(p) is not int or not 1 <= p <= deck.page_count for p in reviewed)):
        return jsonify(error="Invalid reviewed slides."), 400
    if retry_page is not None and (
            type(retry_page) is not int or not 1 <= retry_page <= deck.page_count
            or pages[retry_page - 1]["status"] == "done" or retry_page in reviewed or generate):
        return jsonify(error="Choose an unfinished slide to retry."), 400
    existing = {item.id: item for item in DeckDiagram.query.filter_by(deck_id=deck.id).all()}
    seen, counts, checked = set(), {}, []
    for data in body["items"]:
        if not isinstance(data, dict):
            return jsonify(error="Invalid diagram."), 400
        item_id, page = data.get("id"), data.get("page_number")
        box, title, selected = data.get("box"), data.get("title"), data.get("selected")
        if (type(page) is not int or not 1 <= page <= deck.page_count
                or not isinstance(title, str) or not title.strip() or len(title) > 200
                or not isinstance(selected, bool) or not isinstance(box, list) or len(box) != 4
                or any(type(n) not in (int, float) or not math.isfinite(n) or not 0 <= n <= 1000 for n in box)
                or box[2] - box[0] < 5 or box[3] - box[1] < 5):
            return jsonify(error="Use a title and a valid crop inside the slide."), 400
        if item_id is not None:
            if not isinstance(item_id, str) or item_id not in existing or item_id in seen or existing[item_id].page_number != page:
                return jsonify(error="Invalid diagram selection."), 400
            seen.add(item_id)
        counts[page] = counts.get(page, 0) + 1
        if counts[page] > MAX_REGIONS:
            return jsonify(error=f"Use at most {MAX_REGIONS} diagrams per slide."), 400
        checked.append((item_id, page, box, title.strip(), selected))
    if seen != set(existing):
        return jsonify(error="Keep existing diagrams in the review; uncheck any you do not need."), 400
    if generate and not any(item[4] for item in checked):
        return jsonify(error="Select at least one diagram."), 400
    for page in reviewed:
        if pages[page - 1]["status"] != "done":
            pages[page - 1] = {"status": "done", "count": counts.get(page, 0), "manual_review": True}
    if generate and any(page["status"] != "done" for page in pages):
        return jsonify(error="Review each unfinished slide manually or retry it before generating descriptions."), 409
    updated_payload = {**payload, "revision": payload.get("revision", 0) + 1}
    updated_payload.pop("retry_page", None)
    if generate:
        updated_payload["phase"] = "generate"
    if retry_page is not None:
        updated_payload["retry_page"] = retry_page
    queued = generate or retry_page is not None
    changed = Job.query.filter_by(id=job.id, status=job.status, payload=job.payload).update({
        "payload": json.dumps(updated_payload), "status": "queued" if queued else "done",
        "started_at": None, "finished_at": None, "error": None, "result": None,
    }, synchronize_session=False)
    if not changed:
        db.session.rollback()
        return jsonify(error="This review changed. Reload before editing."), 409
    positions = {}
    for item in existing.values():
        positions[item.page_number] = max(positions.get(item.page_number, 0), item.position)
    for item_id, page, box, title, selected in checked:
        item = existing.get(item_id)
        if item is None:
            positions[page] = positions.get(page, 0) + 1
            item = DeckDiagram(deck_id=deck.id, page_number=page, position=positions[page], kind="manual", image_id="")
            db.session.add(item)
        if item.image_id:
            get_store().delete(item.image_id)
        item.image_id = ""
        item.box_json = json.dumps(box)
        item.title = title
        item.status = ("queued" if generate else "review") if selected else "excluded"
        item.error = None
    deck.pages_json = json.dumps(pages)
    db.session.commit()
    return jsonify(ok=True), 202 if queued else 200


@decks_bp.post("/decks/<deck_id>/diagrams/<item_id>/finalize")
@require_auth
def finalize_diagram(deck_id, item_id):
    """Persist the existing frontend autoDescribe result once, then enable its link."""
    _, item = owned_item(deck_id, item_id)
    if item.status == "ready":
        return jsonify(ok=True)
    if item.status != "awaiting_description":
        return jsonify(error="The diagram is not ready for descriptions yet."), 409
    record = Flowchart.query.filter_by(
        flowchart_id=item.flowchart_id, owner_id=g.user_id, deleted_at=None
    ).first()
    if not record:
        return jsonify(error="The diagram was removed."), 404
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify(error="Expected a JSON object."), 400
    if any(
        not isinstance(body.get(key), str) or not body[key].strip() or len(body[key]) > limit
        for key, limit in (("short_alt", 20000), ("summary", 200000))
    ):
        return jsonify(error="Provide a short description and a long description."), 400
    # A conditional update prevents duplicate finalization from overwriting edits in another tab.
    Flowchart.query.filter_by(
        flowchart_id=item.flowchart_id, owner_id=g.user_id, deleted_at=None, summary=None
    ).update(
        {
            "short_alt": body["short_alt"],
            "summary": body["summary"],
            "public_slug": uuid.uuid4().hex[:12],
            "is_published": True,
            "visibility": "private",
            "image_public": True,
            "published_at": datetime.datetime.utcnow(),
        },
        synchronize_session=False,
    )
    item.status = "ready"
    db.session.commit()
    return jsonify(ok=True)


@decks_bp.post("/decks/<deck_id>/retry")
@require_auth
def retry_deck(deck_id):
    deck = owned_deck(deck_id)
    job = db.session.get(Job, deck.job_id)
    if not job:
        return jsonify(error="The deck job is unavailable."), 409
    payload = json.loads(job.payload)
    payload.pop("retry_page", None)
    payload["revision"] = payload.get("revision", 0) + 1
    changed = Job.query.filter(Job.id == deck.job_id, Job.status.in_(["done", "failed"])).update(
        {
            "status": "queued",
            "started_at": None,
            "finished_at": None,
            "error": None,
            "result": None,
            "payload": json.dumps(payload),
        },
        synchronize_session=False,
    )
    db.session.commit()
    if not changed:
        return jsonify(error="This deck is already queued or processing."), 409
    return jsonify(ok=True)
