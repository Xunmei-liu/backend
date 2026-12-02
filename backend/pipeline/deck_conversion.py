"""Bounded PPTX validation and isolated LibreOffice PDF conversion."""

import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import zipfile

from defusedxml import ElementTree as ET

from backend.pipeline.deck_detection import DeckError, MAX_PAGES, MAX_PDF_BYTES, inspect_pdf

MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_PART_BYTES = 30 * 1024 * 1024
MAX_PARTS = 3000
CONVERSION_LOCK = threading.Lock()
PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
PPTX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"


def inspect_pptx(data):
    """Check the package without extracting archive paths to the filesystem."""
    if not data or len(data) > MAX_PDF_BYTES:
        raise DeckError("The slide deck must be nonempty and 20 MB or smaller.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > MAX_PARTS or len(names) != len(set(names)):
                raise ValueError("Invalid package entries")
            if sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
                raise ValueError("Expanded package is too large")
            for entry in entries:
                name = entry.filename
                if (PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
                        or "\\" in name or entry.flag_bits & 1
                        or entry.file_size > MAX_PART_BYTES):
                    raise ValueError("Unsafe package entry")
                if any(token in name.lower() for token in ("vbaproject", "activex", "oleobject")):
                    raise ValueError("Active content is unsupported")
                # Parse all XML with entities and DTDs disabled, and verify CRCs.
                part = archive.read(entry)
                if name.endswith((".xml", ".rels")):
                    root = ET.fromstring(part, forbid_dtd=True)
                    for element in root.iter():
                        if element.get("TargetMode", "").lower() == "external":
                            if not element.get("Type", "").endswith("/hyperlink"):
                                raise ValueError("Linked external media is unsupported")
                        if "macroEnabled" in element.get("ContentType", ""):
                            raise ValueError("Macros are unsupported")
            content_types = ET.fromstring(archive.read("[Content_Types].xml"), forbid_dtd=True)
            if not any(e.get("PartName") == "/ppt/presentation.xml"
                       and e.get("ContentType") == PPTX_CONTENT_TYPE for e in content_types):
                raise ValueError("Not a PPTX presentation")
            root = ET.fromstring(archive.read("ppt/presentation.xml"), forbid_dtd=True)
            count = len(root.findall(f"{{{PRESENTATION_NS}}}sldIdLst/{{{PRESENTATION_NS}}}sldId"))
            if not 1 <= count <= MAX_PAGES:
                raise DeckError(f"Use a PowerPoint with 1 to {MAX_PAGES} slides for this demo.")
            return count
    except DeckError:
        raise
    except Exception as exc:
        raise DeckError(
            "This PPTX cannot be opened safely. Use an unencrypted PPTX with embedded "
            "images and no macros, or export it as PDF."
        ) from exc


def inspect_upload(data, filename):
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        return "pdf", inspect_pdf(data)
    if suffix == ".pptx":
        return "pptx", inspect_pptx(data)
    raise DeckError("Please upload a PDF or PPTX slide deck.")


def libreoffice_binary():
    configured = os.environ.get("LIBREOFFICE_BIN")
    candidates = [configured] if configured else [
        shutil.which("soffice"), "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(Path(candidate).resolve())
    raise DeckError("PowerPoint conversion is unavailable on this server. Upload a PDF instead.")


def sandbox_command(command, directory):
    """Fail closed when the host cannot isolate uploaded Office documents."""
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
        binary = Path(command[0])
        app = next((p for p in binary.parents if p.suffix == ".app"), binary.parent)
        allowed = f"(require-any (subpath {json.dumps(str(app))}) (subpath {json.dumps(str(directory))}))"
        # macOS needs system caches outside its application bundle. Protect user
        # data and other temporary files while allowing those system resources.
        profile = ("(version 1)(allow default)(deny network*)"
                   "(deny file-read-data (require-all (require-any (subpath \"/Users\")"
                   " (subpath \"/Volumes\") (subpath \"/private/var/folders\"))"
                   f" (require-not {allowed})))"
                   "(deny file-write* (require-not (require-any"
                   f" (subpath {json.dumps(str(directory))}) (literal \"/dev/null\"))))")
        return ["/usr/bin/sandbox-exec", "-p", profile, *command]
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        args = [shutil.which("bwrap"), "--unshare-all", "--die-with-parent", "--new-session"]
        for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/fonts", "/etc/ld.so.cache",
                     "/etc/passwd", "/etc/group", "/etc/localtime"):
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        return [*args, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--bind", str(directory), str(directory), "--chdir", str(directory), *command]
    raise DeckError("Safe PowerPoint conversion is unavailable on this server. Upload a PDF instead.")


def convert_pptx_to_pdf(data):
    expected_pages = inspect_pptx(data)
    binary = libreoffice_binary()
    with CONVERSION_LOCK, tempfile.TemporaryDirectory(prefix="deck-conversion-") as temp:
        directory = Path(temp).resolve()
        source = directory / "slides.pptx"
        output = directory / "output"
        profile = directory / "profile"
        output.mkdir()
        (profile / "user").mkdir(parents=True)
        source.write_bytes(data)
        # Disable macros even for presentations passing the package checks.
        (profile / "user" / "registrymodifications.xcu").write_text(
            '<?xml version="1.0"?><oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
            '</item></oor:items>', encoding="utf-8"
        )
        command = sandbox_command([
            binary, f"-env:UserInstallation={profile.as_uri()}", "--headless",
            "--norestore", "--nodefault", "--convert-to",
            'pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}',
            "--outdir", str(output), str(source),
        ], directory)
        # No API keys, database credentials, or inherited Office profiles reach the process.
        environment = {"PATH": "/usr/bin:/bin", "HOME": str(directory), "TMPDIR": str(directory),
                       "LANG": "en_US.UTF-8", "SAL_USE_VCLPLUGIN": "svp"}
        runner = Path(__file__).with_name("conversion_runner.py")
        timeout = max(1, min(300, int(os.environ.get("PPTX_CONVERSION_TIMEOUT", "120"))))
        try:
            process = subprocess.Popen(
                [sys.executable, str(runner), *command], cwd=directory, env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise DeckError("PowerPoint conversion timed out. Try exporting your slides as PDF.") from exc
            finally:
                # Kill descendants as well, including a stranded LibreOffice process.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            pdf_path = output / "slides.pdf"
            if process.returncode != 0 or not pdf_path.is_file():
                raise DeckError("PowerPoint conversion failed. Try exporting your slides as PDF.")
            if pdf_path.stat().st_size > MAX_PDF_BYTES:
                raise DeckError("The converted PDF exceeds 20 MB. Try a smaller slide deck.")
            pdf = pdf_path.read_bytes()
            if inspect_pdf(pdf) != expected_pages:
                raise DeckError("Some slides could not be converted. Export the PowerPoint as PDF instead.")
            return pdf
        except OSError as exc:
            raise DeckError("PowerPoint conversion could not start. Upload a PDF instead.") from exc
