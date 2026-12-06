"""ProcurePilot: local REST API for electrical bid leveling.
Start: python -m uvicorn api:app --host 127.0.0.1 --port 8000
"""

import logging
import json
from collections import OrderedDict
from copy import deepcopy
from threading import Lock
import os
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from procurement_engine import analyze, raw_rows
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

app = FastAPI(
    title="ProcurePilot Electrical Bid Leveling",
    version="1.1.0",
    description="Evidence-backed, conditional electrical procurement comparison."
)

logger = logging.getLogger(__name__)

# Allow trusted frontend origins.
origins = os.getenv(
    "FRONTEND_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000,"
    "http://localhost:5173,http://127.0.0.1:5173,"
    "http://localhost:5500,http://127.0.0.1:5500"
).split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in origins if x.strip()],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"]
)

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_QUOTES = 10
MAX_PAGES = 100

# Cache only successful, schema-valid extractions.
# Never cache recommendations.
CACHE_MAX = 16
CACHE_TTL = 20 * 60

_cache = OrderedDict()
_cache_lock = Lock()

PROJECT_ROOT = Path(__file__).resolve().parent

RETRYABLE_PROVIDER_CODES = {500, 502, 503, 504}
MAX_ATTEMPTS = 3


# ==========================================
# 1. REQUEST SCHEMAS
# ==========================================

class DocumentPair(BaseModel):
    raw: dict[str, Any]
    structured: dict[str, Any]


class StructuredRequest(BaseModel):
    boq: DocumentPair
    quotations: list[DocumentPair] = Field(
        min_length=1,
        max_length=MAX_QUOTES
    )


@app.get("/")
def root():
    from pathlib import Path
    from fastapi.responses import FileResponse
    return FileResponse(Path(__file__).resolve().parent / "frontend" / "index.html")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "ProcurePilot",
        "api_version": app.version
    }


# ==========================================
# 3. DOCUMENT VALIDATION
# ==========================================

def validate_roles(boq, quotes):

    if str(
        boq[1]["procurement_data"]["document_type"]
    ).strip().casefold() != "boq":

        raise ValueError(
            "BOQ input was not classified as a BOQ"
        )

    if any(
        str(
            pair[1]["procurement_data"]["document_type"]
        ).strip().casefold() != "quotation"
        for pair in quotes
    ):
        raise ValueError(
            "Each quotation input must be classified as Quotation"
        )

    names = [
        boq[0]["document"],
        *(q[0]["document"] for q in quotes)
    ]

    if len({str(n).casefold() for n in names}) != len(names):

        raise ValueError(
            "Each document must have a distinct filename"
        )


# ==========================================
# 4. COMPARISON ENGINE
# ==========================================

def compare_pairs(boq, quotes, started, mode):

    validate_roles(boq, quotes)

    result = analyze(
        boq[0],
        boq[1],
        quotes
    )

    metadata = result.setdefault(
        "processing_metadata",
        {}
    )

    extraction = []

    for raw, structured in [boq, *quotes]:

        m = structured.get(
            "extraction_metadata",
            {}
        )

        extraction.append({
            "document": raw["document"],
            **{
                key: m.get(key)
                for key in [
                    "model",
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "processing_time_seconds",
                    "extraction_source",
                    "api_attempts"
                ]
            }
        })

    metadata.update({
        "request_mode": mode,

        "elapsed_seconds": round(
            time.perf_counter() - started,
            3
        ),

        "extractions": extraction,

        "api_version": app.version,

        "additional_api_cost":
            None if mode == "pdf" else 0,

        "comparison_api_cost": 0,

        "cost_note":
            "Only live calls incur Gemini usage. "
            "Cached token/time counts are historical; "
            "failed attempts may also incur usage."
            if mode == "pdf"
            else "No live model calls in structured mode."
    })

    return result


# ==========================================
# 5. STANDALONE STRUCTURED API
# ==========================================

@app.post(
    "/analyze-structured",
    response_model=dict[str, Any]
)
def analyze_structured(request: StructuredRequest):

    try:

        return compare_pairs(
            (
                request.boq.raw,
                request.boq.structured
            ),
            [
                (q.raw, q.structured)
                for q in request.quotations
            ],
            time.perf_counter(),
            "structured"
        )

    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        ArithmeticError
    ):

        logger.warning(
            "Structured inputs rejected",
            exc_info=True
        )

        raise HTTPException(
            422,
            "Invalid or unsupported document data; "
            "check schema, roles and evidence."
        )

    except Exception:

        logger.exception(
            "Structured analysis failed"
        )

        raise HTTPException(
            500,
            "Analysis failed; check the backend terminal."
        )


# ==========================================
# 6. SECURE PDF UPLOAD
# ==========================================

def save_pdf(
    upload: UploadFile,
    folder: Path,
    existing: set[str]
) -> Path:

    name = (
        upload.filename or ""
    ).replace("\\", "/").rsplit("/", 1)[-1]

    if (
        not name
        or not name.lower().endswith(".pdf")
        or re.search(r'[<>:"|?*\x00-\x1f]', name)
    ):

        raise HTTPException(
            400,
            "Please upload named PDF files only."
        )

    if name.casefold() in existing:

        raise HTTPException(
            400,
            "Use a different filename for every PDF."
        )

    existing.add(name.casefold())

    target = folder / name
    total = 0

    with target.open("wb") as out:

        chunk = upload.file.read(1024 * 1024)

        if not chunk.startswith(b"%PDF-"):

            raise HTTPException(
                400,
                f"{name}: file does not contain a PDF header."
            )

        while chunk:

            total += len(chunk)

            if total > MAX_FILE_BYTES:

                raise HTTPException(
                    413,
                    "Each PDF must be at most 10 MB."
                )

            out.write(chunk)

            chunk = upload.file.read(1024 * 1024)

    return target


# ==========================================
# 7. TABLE RECOVERY
# ==========================================

def recover_positioned_table(page):

    """
    Recover aligned text cells only when an explicit
    supported table header is present.
    Never invent values.
    """

    lines = []

    for block in page.get_text("dict")["blocks"]:

        for line in block.get("lines", []):

            text = "".join(
                s["text"] for s in line["spans"]
            ).strip()

            if text:

                x, y, _, _ = line["bbox"]

                lines.append((x, y, text))

    bands = []

    for x, y, text in sorted(
        lines,
        key=lambda v: (v[1], v[0])
    ):

        if not bands or abs(y - bands[-1][0]) > 2.5:

            bands.append((y, []))

        bands[-1][1].append((x, text))

    headers = [
        [
            "ID",
            "Material",
            "Mandatory specification",
            "Unit",
            "Qty"
        ],

        [
            "Ref",
            "Description / offered specification",
            "Unit",
            "Qty",
            "List INR",
            "Disc",
            "Amount INR"
        ],

        [
            "Ref",
            "Description / offered specification",
            "Unit",
            "Qty",
            "Net INR",
            "Amount INR"
        ],
    ]

    for i, (_, cells) in enumerate(bands):

        cells = sorted(cells)

        labels = [t for _, t in cells]

        if labels not in headers:

            continue

        positions = [x for x, _ in cells]

        rows = [labels]

        for _, band in bands[i + 1:]:

            row = [""] * len(labels)

            for x, text in sorted(band):

                j = min(
                    range(len(positions)),
                    key=lambda j: abs(x - positions[j])
                )

                if abs(x - positions[j]) > 9 or row[j]:

                    row = None
                    break

                row[j] = text

            if row is None:

                break

            if (
                row[0]
                and re.fullmatch(
                    r"[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*",
                    row[0]
                )
                and all(row)
            ):

                rows.append(row)

            elif (
                len(rows) > 1
                and not row[0]
                and row[1]
                and not any(row[2:])
            ):

                rows[-1][1] += " " + row[1]

            else:

                break

        if len(rows) > 1:

            return rows

    return None


# ==========================================
# 8. PDF READING
# ==========================================

def read_pdf(path: Path):

    from pdf_reader import extract_pdf
    import pymupdf

    with pymupdf.open(path) as document:

        if document.needs_pass:

            raise HTTPException(
                422,
                "Password-protected PDFs are unsupported."
            )

        if len(document) > MAX_PAGES:

            raise HTTPException(
                413,
                "Each PDF must have at most 100 pages."
            )

    raw = extract_pdf(path)

    if (
        not raw_rows(raw, True)
        and not any(
            r["amount"] is not None
            for r in raw_rows(raw, False)
        )
    ):

        with pymupdf.open(path) as doc:

            for page, record in zip(
                doc,
                raw["pages"]
            ):

                table = recover_positioned_table(page)

                if table:

                    record.setdefault(
                        "tables", []
                    ).append(table)

                    record.setdefault(
                        "raw_tables", []
                    ).append(table)

                    raw.setdefault(
                        "warnings", []
                    ).append(
                        f"Page {record['page_number']}: "
                        "recovered aligned material table "
                        "from PDF text positions"
                    )

    if (
        not raw.get("pages")
        or any(
            not p.get("text", "").strip()
            for p in raw["pages"]
        )
    ):

        raise HTTPException(
            422,
            f"{path.name}: unreadable or scanned page; "
            "OCR/manual review needed."
        )

    return raw


# ==========================================
# 9. GEMINI ERROR HANDLING
# ==========================================

def provider_code(error):

    value = getattr(error, "code", None)

    if value is None:

        value = getattr(
            error,
            "status_code",
            None
        )

    try:

        number = int(value)

        return (
            number
            if 400 <= number <= 599
            else None
        )

    except (
        ValueError,
        TypeError,
        OverflowError
    ):

        return None


def safe_close(client):

    if client is None:

        return

    try:

        close = getattr(client, "close", None)

        if callable(close):

            close()

    except Exception as error:

        logger.warning(
            "Gemini client cleanup failed (%s)",
            type(error).__name__
        )


# ==========================================
# 10. DOCUMENT FINGERPRINT
# ==========================================

def get_fingerprint(extractor, raw, model):

    fingerprint = getattr(
        extractor,
        "extraction_fingerprint",
        None
    )

    schema = getattr(
        extractor,
        "ProcurementDocument",
        None
    )

    if not callable(fingerprint) or schema is None:

        return None

    try:

        value = fingerprint(raw, model)

        return (
            value
            if isinstance(value, str)
            and re.fullmatch(r"[a-f0-9]{64}", value)
            else None
        )

    except Exception as error:

        logger.warning(
            "Extraction fingerprint unavailable (%s)",
            type(error).__name__
        )

        return None


# ==========================================
# 11. CACHE VALIDATION
# ==========================================

def valid_cached(
    extractor,
    result,
    raw,
    model,
    fingerprint
):

    if not fingerprint or not isinstance(result, dict):

        return False

    try:

        info = result["extraction_metadata"]

        if (
            info.get("input_fingerprint") != fingerprint
            or info.get("model") != model
        ):

            return False

        validated = (
            extractor.ProcurementDocument.model_validate(
                result["procurement_data"]
            )
        )

        return validated.document_name == raw["document"]

    except Exception:

        return False


def cached_extraction(
    extractor,
    raw,
    model,
    fingerprint
):

    if not fingerprint:

        return None

    with _cache_lock:

        item = _cache.get(fingerprint)

        if item:

            stamp, result = item

            if (
                time.monotonic() - stamp <= CACHE_TTL
                and valid_cached(
                    extractor,
                    result,
                    raw,
                    model,
                    fingerprint
                )
            ):

                _cache.move_to_end(fingerprint)

                return deepcopy(result), "memory_cache"

            _cache.pop(fingerprint, None)

    # Reuse existing extraction only if its fingerprint
    # exactly matches the current input.

    name = raw["document"]

    if (
        not isinstance(name, str)
        or Path(name).name != name
        or "/" in name
        or chr(92) in name
    ):

        return None

    path = (
        PROJECT_ROOT
        / "structured_outputs"
        / (Path(name).stem + "_structured.json")
    )

    try:

        result = json.loads(
            path.read_text(encoding="utf-8")
        )

        if valid_cached(
            extractor,
            result,
            raw,
            model,
            fingerprint
        ):

            return result, "existing_extraction"

    except (
        OSError,
        ValueError,
        UnicodeError
    ):

        pass

    return None


def remember_extraction(
    extractor,
    raw,
    model,
    fingerprint,
    result
):

    if not valid_cached(
        extractor,
        result,
        raw,
        model,
        fingerprint
    ):

        return

    with _cache_lock:

        _cache[fingerprint] = (
            time.monotonic(),
            deepcopy(result)
        )

        _cache.move_to_end(fingerprint)

        while len(_cache) > CACHE_MAX:

            _cache.popitem(last=False)


# ==========================================
# 12. GEMINI EXTRACTION WITH AUTOMATIC RETRY
# ==========================================

def extract_pairs(raws):

    import ai_extractor as extractor

    model = os.getenv("GEMINI_MODEL")

    if not model:

        raise HTTPException(
            503,
            "GEMINI_MODEL is missing from the backend .env."
        )

    pairs = []

    for raw in raws:

        name = raw["document"]

        print(
            "Processing:",
            name,
            flush=True
        )

        fingerprint = get_fingerprint(
            extractor,
            raw,
            model
        )

        cached = cached_extraction(
            extractor,
            raw,
            model,
            fingerprint
        )

        if cached is not None:

            result, source = cached

            result["extraction_metadata"].update(
                extraction_source=source,
                api_attempts=0
            )

            pairs.append((raw, result))

            print(
                "REUSED matching extraction:",
                name,
                flush=True
            )

            continue

        if not os.getenv("GEMINI_API_KEY"):

            raise HTTPException(
                503,
                "GEMINI_API_KEY is missing from the backend .env."
            )

        for attempt in range(1, MAX_ATTEMPTS + 1):

            client = None
            code = None

            try:

                print(
                    f"Gemini attempt "
                    f"{attempt}/{MAX_ATTEMPTS}: {name}",
                    flush=True
                )

                # Keep the owning client alive.
                # Create a fresh client for each attempt.

                client = extractor.create_client()

                result = extractor.extract_document(
                    raw,
                    client,
                    model
                )

                if fingerprint:

                    result["extraction_metadata"][
                        "input_fingerprint"
                    ] = fingerprint

                result["extraction_metadata"].update(
                    extraction_source="live_gemini",
                    api_attempts=attempt
                )

                remember_extraction(
                    extractor,
                    raw,
                    model,
                    fingerprint,
                    result
                )

                pairs.append((raw, result))

                print(
                    "SUCCESS:",
                    name,
                    flush=True
                )

                break

            except (
                ImportError,
                ModuleNotFoundError
            ):

                raise

            except Exception as error:

                code = provider_code(error)
                print("GEMINI_DETAIL:", str(getattr(error, "message", "")).replace(os.getenv("GEMINI_API_KEY") or "__NONE__", "[REDACTED]")[:600], flush=True)

                print(
                    f"FAILED: {name} | "
                    f"{type(error).__name__} | "
                    f"provider code: {code}",
                    flush=True
                )

                if (
                    code in RETRYABLE_PROVIDER_CODES
                    and attempt < MAX_ATTEMPTS
                ):

                    pass

                elif code == 429:

                    raise HTTPException(
                        429,
                        f"Gemini rate limit or quota "
                        f"reached while processing {name}. "
                        "Try later or check your quota."
                    ) from None

                elif code in (401, 403, 404):

                    raise HTTPException(
                        502,
                        f"Gemini rejected {name} "
                        f"(provider code {code}). "
                        "Check API key access and "
                        "model configuration."
                    ) from None

                elif code in RETRYABLE_PROVIDER_CODES:

                    raise HTTPException(
                        502,
                        f"Gemini temporarily failed for {name} "
                        f"(provider code {code}) "
                        f"after {attempt} attempts. "
                        "Try later or use the structured endpoint."
                    ) from None

                elif code == 400:

                    raise HTTPException(
                        502,
                        f"Gemini rejected the request for {name} "
                        "(provider code 400). "
                        "Check model and extraction schema."
                    ) from None

                else:

                    raise HTTPException(
                        502,
                        f"Extraction failed for {name} "
                        f"({type(error).__name__}). "
                        "Check the backend terminal; "
                        "manual review may be required."
                    ) from None

            finally:

                safe_close(client)

            delay = 5 * attempt

            print(
                f"Retrying {name} in {delay} seconds...",
                flush=True
            )

            time.sleep(delay)

    return pairs


# ==========================================
# 13. MAIN PDF ANALYSIS API
# ==========================================

@app.post(
    "/analyze",
    response_model=dict[str, Any]
)
def analyze_pdfs(
    boq: UploadFile = File(...),
    quotations: list[UploadFile] = File(...)
):

    """
    BOQ + quotation PDFs
    -> PDF reading
    -> AI extraction
    -> validation
    -> comparison
    -> recommendation
    """

    start = time.perf_counter()

    if not 1 <= len(quotations) <= MAX_QUOTES:

        raise HTTPException(
            400,
            "Upload between 1 and 10 quotation PDFs."
        )

    try:

        with TemporaryDirectory(
            prefix="procurepilot-"
        ) as temp:

            folder = Path(temp)

            existing = set()

            paths = [
                save_pdf(f, folder, existing)
                for f in [boq, *quotations]
            ]

            # Read uploaded PDFs.

            try:

                raws = [
                    read_pdf(p)
                    for p in paths
                ]

                if (
                    not raw_rows(raws[0], True)
                    or any(
                        not any(
                            r["amount"] is not None
                            for r in raw_rows(raw, False)
                        )
                        for raw in raws[1:]
                    )
                ):

                    raise HTTPException(
                        422,
                        "Unsupported material table layout. "
                        "Review the PDF or use structured input."
                    )

            except HTTPException:

                raise

            except (
                ImportError,
                ModuleNotFoundError
            ):

                raise

            except Exception:

                logger.warning(
                    "PDF parsing failed",
                    exc_info=True
                )

                raise HTTPException(
                    422,
                    "Could not read PDF; check for "
                    "corruption or unsupported format."
                )

            # Run Gemini extraction.

            try:

                pairs = extract_pairs(raws)

            except HTTPException:

                raise

            except (
                ImportError,
                ModuleNotFoundError
            ):

                raise

            except Exception as error:

                logger.error(
                    "Gemini extraction failed (%s)",
                    type(error).__name__
                )

                raise HTTPException(
                    502,
                    "Gemini extraction failed. Check the "
                    "backend API key, model and quota."
                )

            # Run the procurement comparison engine.

            try:

                return compare_pairs(
                    pairs[0],
                    pairs[1:],
                    start,
                    "pdf"
                )

            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                IndexError,
                ArithmeticError
            ):

                logger.warning(
                    "Comparison needs review",
                    exc_info=True
                )

                raise HTTPException(
                    422,
                    "Document format or evidence "
                    "could not be analyzed reliably."
                )

    except HTTPException:

        raise

    except (
        ImportError,
        ModuleNotFoundError
    ):

        logger.exception(
            "Backend dependency missing"
        )

        raise HTTPException(
            503,
            "Backend dependency or project file missing; "
            "check terminal."
        )

    except Exception:

        logger.exception(
            "PDF workflow failed"
        )

        raise HTTPException(
            500,
            "Analysis failed; check the backend terminal."
        )

    finally:

        for upload in [boq, *quotations]:

            upload.file.close()