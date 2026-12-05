"""Checkpointed deck processing. Run with the existing single-worker queue."""

import json
import uuid
from datetime import datetime

from backend.db import db
from backend.image_store import get_store
from backend.models import DeckDiagram, Flowchart, SlideDeck
from backend.descriptions.image_description import describe_image, description_document
from backend.pipeline.deck_conversion import convert_pptx_to_pdf
from backend.pipeline.deck_detection import (
    DeckError,
    crop_region,
    detect_regions,
    embedded_image_boxes,
    refine_regions,
    render_slide,
    intersection_over_union,
    MAX_REGIONS,
)


def process_deck(deck_id, describe=None, phase="legacy", retry_page=None):
    """Keep successful crops and completed descriptions on retry."""
    describe = describe or describe_image
    deck = db.session.get(SlideDeck, deck_id)
    if deck is None:
        raise DeckError("The slide deck no longer exists.")
    if deck.source_type == "pptx" and deck.conversion_status != "ready":
        deck.conversion_status = "converting"
        deck.conversion_error = None
        db.session.commit()
        try:
            pdf = convert_pptx_to_pdf(deck.source_data or b"")
            # Save the PDF and checkpoint together. Retries never reconvert a saved PDF.
            deck.pdf_data = pdf
            deck.source_data = None
            deck.conversion_status = "ready"
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            message = str(exc) if isinstance(exc, DeckError) else "PowerPoint conversion failed. Try exporting as PDF."
            deck.conversion_status = "failed"
            deck.conversion_error = message
            db.session.commit()
            raise DeckError(message) from exc
    pages = json.loads(deck.pages_json)
    for index, page_status in enumerate(pages):
        if phase == "generate" or page_status["status"] == "done" or (retry_page is not None and retry_page != index + 1):
            continue
        try:
            if not deck.pdf_data:
                raise DeckError("The source PDF is unavailable. Please upload it again.")
            image = render_slide(deck.pdf_data, index)
            try:
                regions = refine_regions(
                    detect_regions(image), embedded_image_boxes(deck.pdf_data, index)
                )
                existing = DeckDiagram.query.filter_by(deck_id=deck.id, page_number=index + 1).all()
                # Manual crops saved before a retry must keep their identity and geometry.
                regions = [region for region in regions if not any(
                    intersection_over_union(region["box_2d"], json.loads(item.box_json)) > 0.85
                    for item in existing
                )][:max(0, MAX_REGIONS - len(existing))]
                start = max((item.position for item in existing), default=0) + 1
                for position, region in enumerate(regions, start):
                    image_id = get_store().put(
                        deck.owner_id, crop_region(image, region["box_2d"]), "image/png"
                    )
                    db.session.add(
                        DeckDiagram(
                            deck_id=deck.id,
                            page_number=index + 1,
                            position=position,
                            title=region["name"],
                            kind=region["kind"],
                            box_json=json.dumps(region["box_2d"]),
                            image_id=image_id,
                            status="review" if phase == "detect" else "queued",
                        )
                    )
                pages[index] = {"status": "done", "count": len(existing) + len(regions)}
                deck.pages_json = json.dumps(pages)
                db.session.commit()  # Crops and the page checkpoint are atomic.
            finally:
                image.close()
        except Exception as exc:
            db.session.rollback()
            pages[index] = {
                "status": "failed",
                "error": (
                    str(exc)
                    if isinstance(exc, DeckError)
                    else "This slide could not be processed. Retry the deck."
                ),
            }
            deck.pages_json = json.dumps(pages)
            db.session.commit()

    if phase == "detect":
        return {"deck_id": deck.id}

    if phase == "legacy" and all(page["status"] == "done" for page in pages):
        deck.pdf_data = None
        db.session.commit()

    items = (
        DeckDiagram.query.filter_by(deck_id=deck.id)
        .order_by(DeckDiagram.page_number, DeckDiagram.position)
        .all()
    )
    for item in items:
        if item.status in ("ready", "excluded"):
            continue
        item.status = "processing"
        item.error = None
        db.session.commit()
        try:
            if not item.image_id:
                if not deck.pdf_data:
                    raise DeckError("The source PDF is unavailable. Please upload it again.")
                image = render_slide(deck.pdf_data, item.page_number - 1)
                try:
                    item.image_id = get_store().put(
                        deck.owner_id, crop_region(image, json.loads(item.box_json), padding=0), "image/png"
                    )
                    db.session.commit()
                finally:
                    image.close()
            stored = get_store().get(item.image_id, deck.owner_id)
            if not stored:
                raise DeckError("The cropped image is missing. Please upload the deck again.")
            record = Flowchart.query.filter_by(
                flowchart_id=item.flowchart_id, owner_id=deck.owner_id, deleted_at=None
            ).first() if item.flowchart_id else None
            if record and (record.short_alt or record.summary):
                item.status = "ready"
                db.session.commit()
                continue
            description = describe(stored[0], stored[1])
            if record is None:
                record = Flowchart(
                    flowchart_id=str(uuid.uuid4()),
                    owner_id=deck.owner_id,
                    title=item.title,
                    json_data=json.dumps(description_document()),
                    flowchart_type="unknown",
                    image_id=item.image_id,
                    image_mime="image/png",
                    visibility="private",
                )
            record.json_data = json.dumps(description_document())
            record.short_alt = description["short_alt"]
            record.summary = description["summary"]
            record.public_slug = record.public_slug or uuid.uuid4().hex[:12]
            record.is_published = True
            record.image_public = True
            record.published_at = datetime.utcnow()
            db.session.add(record)
            item.flowchart_id = record.flowchart_id
            item.status = "ready"
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            item.status = "failed"
            item.error = (
                str(exc)
                if isinstance(exc, DeckError)
                else "Image description failed. Check Gemini settings and retry."
            )
            db.session.commit()

    if phase == "generate" and all(item.image_id or item.status == "excluded" for item in items):
        deck.pdf_data = None
        db.session.commit()
    return {"deck_id": deck.id}
