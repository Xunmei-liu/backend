# PDF and PowerPoint slide decks

Upload a PDF or PPTX, review detected diagram crops, then generate AI alt
text and descriptions. Users can adjust, exclude, or add diagram regions before
generating shareable links. Descriptions appear beside each finished crop.

## Processing

1. The authenticated upload route validates and stores the file privately.
2. It returns HTTP 202 and queues the existing process_deck job.
3. For PPTX, the single worker converts the file to PDF with LibreOffice.
4. The PDF and ready conversion checkpoint are committed together. Original PPTX
   bytes are removed only after success. Retries reuse the saved PDF.
5. Detection renders PDF pages, finds diagrams with the configured vision model, and saves crops.
6. The owner reviews crops and confirms description generation.

Detection failures do not hide crop review on successful slides. Unfinished
slides still show their original image. The owner can draw boxes and explicitly
confirm manual review (including a slide needing no diagrams), or retry that
slide. The review API saves all crop edits and queues a single-slide retry in
one revision-checked transaction. Retries preserve manual crops and successful
pages. Generation requires every unfinished slide to be resolved first, and
does not run detection again on manually reviewed slides.

The demo uses `AI_PROVIDER=gemini`, with `GEMINI_DECK_MODEL` and
`GEMINI_DESCRIPTION_MODEL` set to `gemini-2.5-flash`, matching the original
slide pipeline. This is an explicit configuration, not a fallback from
OpenRouter. Keep the Gemini key server-side and restart web and worker
processes after switching. Existing descriptions are not regenerated.

Conversion runs outside the HTTP request. GET /decks/<id> includes source_type
and conversion_status (queued, converting, ready, failed). Safe conversion
errors appear on the results page. Failed conversions retain the source for
retry. Worker restarts resume from existing checkpoints.

## Setup

- Install requirements.txt, including defusedxml for safe XML parsing.
- Configure the backend provider and key as described in [OpenRouter setup](openrouter.md).
  Never put keys in frontend VITE_* variables.
- Apply migrations with: python -m flask --app backend.app_factory:create_app db upgrade
  Migration 0009 adds PPTX fields without changing old PDF rows.
- Install LibreOffice Impress and fonts on the backend host.
- Set LIBREOFFICE_BIN to an absolute executable path if soffice is not on PATH.
  On macOS, /Applications/LibreOffice.app/Contents/MacOS/soffice is also discovered.
- PPTX_CONVERSION_TIMEOUT defaults to 120 seconds and is clamped to 1-300 seconds.
- Run exactly one queue worker, either standalone or in-process, never both.
  Keep RUN_JOBS_INLINE=0 for the slide-deck workflow.

Run the API and worker in separate terminals:

```sh
python -m flask --app backend.app:app run --host 127.0.0.1 --port 4999 --no-reload
python -m backend.jobs.worker
```

Set the frontend's VITE_API_URL to the backend and open /decks/new.

## Conversion isolation and deployment

Each conversion uses a private temporary directory, an independent LibreOffice
profile with macros disabled, fixed filenames, and a scrubbed environment with
no application credentials. No shell is used. Timeout cleanup kills the process
group and removes temporary files. Child limits cap CPU time, file size, open
files, and (on Linux) virtual address space at 2 GiB. This is a safety ceiling,
not a promise that a smaller hosting instance cannot run out of RAM.

Linux uses Bubblewrap with a private network namespace and only system runtime
files plus the job directory mounted. macOS uses sandbox-exec to deny networking,
protect user directories and other temporary files, and restrict writes to the
job directory. Conversion fails rather than running without isolation.

The Dockerfile includes LibreOffice, fonts, and Bubblewrap. Before deployment,
verify that the host permits Bubblewrap/user namespaces. Installing the package
alone does not guarantee the host permits the sandbox. If namespaces are
unavailable, use a separately isolated conversion service or keep PDF uploads.
Do not disable isolation to work around the restriction. Measure conversion
memory on the chosen instance before enabling concurrent work.

## Limits and fidelity

- PDF/PPTX only, 1-20 slides and 20 MB maximum. Converted PDFs must also fit 20 MB.
- PPTX packages allow up to 3,000 entries, 100 MB total uncompressed data, and
  30 MB per part. Invalid XML, DTDs/entities, traversal paths, duplicate entries,
  encryption, macros/ActiveX/OLE objects, and externally linked media are
  rejected. Ordinary hyperlinks are allowed but not followed.
- Hidden slides are included in source slide order. Notes are not exported.
  Animations and videos are not preserved as interactive media.
- Fonts, SmartArt, equations, or other complex layouts may differ from PowerPoint.
  Review previews and use a PowerPoint-exported PDF when fidelity matters.
- AI crops and descriptions still need human review.
- Uploads and sources are owner-only. Finished diagrams are shared by link, not
  automatically listed in Browse. Use non-sensitive test slides.
- The original PPTX is removed after conversion. The converted PDF is retained
  for crop review and removed after selected crops have been saved for generation.

## Tests

```sh
AUTH_MODE=dev RUN_WORKER_IN_PROCESS=0 python -m unittest tests.test_decks tests.test_deck_conversion -v
```

Automated tests mock AI and conversion. They cover file validation, unsafe
packages, timeout cleanup, queueing, retry checkpoints, conversion errors,
crop review, generation, and owner isolation. Real integration tests must also
upload a PPTX through the browser, review converted slides, generate descriptions,
and open resulting links.
