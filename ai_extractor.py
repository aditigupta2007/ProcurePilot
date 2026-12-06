import hashlib
import os
import json
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

from schema import ProcurementDocument
from prompts import EXTRACTION_PROMPT


# ==========================================
# 1. PROJECT CONFIGURATION
# ==========================================

PROJECT_FOLDER = Path(__file__).resolve().parent

load_dotenv(PROJECT_FOLDER / ".env")

INPUT_FOLDER = PROJECT_FOLDER / "outputs"
OUTPUT_FOLDER = PROJECT_FOLDER / "structured_outputs"


# ==========================================
# 2. CONNECT TO GEMINI
# ==========================================

def create_client():

    api_key = os.getenv("GEMINI_API_KEY")

    if not api_key:
        raise ValueError("Gemini API key not found")

    return genai.Client(api_key=api_key)


# ==========================================
# 3. MAKE GEMINI-COMPATIBLE SCHEMA
# ==========================================

def make_gemini_schema():

    schema = ProcurementDocument.model_json_schema()

    def clean(node):

        if isinstance(node, dict):

            node.pop("additionalProperties", None)

            for value in node.values():
                clean(value)

        elif isinstance(node, list):

            for item in node:
                clean(item)

    clean(schema)

    return schema


# ==========================================
# 4. AI EXTRACTION FUNCTION
# ==========================================

def extract_document(raw_data, client, model_name):

    start_time = time.perf_counter()

    document_text = json.dumps(
        raw_data,
        ensure_ascii=False
    )

    response = client.models.generate_content(
        model=model_name,
        contents=document_text,
        config=types.GenerateContentConfig(
            system_instruction=EXTRACTION_PROMPT,
            response_mime_type="application/json",
            response_schema=make_gemini_schema()
        )
    )

    if not response.text:
        raise ValueError("Gemini returned an empty response")

    # Strict local validation
    validated_data = ProcurementDocument.model_validate_json(
        response.text
    )

    # Verify document identity
    if validated_data.document_name != raw_data["document"]:
        raise ValueError("Document name mismatch")

    elapsed_time = time.perf_counter() - start_time

    usage = response.usage_metadata

    metadata = {
        "model": model_name,

        "processing_time_seconds": round(
            elapsed_time, 2
        ),

        "input_tokens": getattr(
            usage, "prompt_token_count", None
        ),

        "output_tokens": getattr(
            usage, "candidates_token_count", None
        ),

        "total_tokens": getattr(
            usage, "total_token_count", None
        ),

        "validation_status": "schema_valid",

        "evidence_verified": False,

        "human_review_required": True
    }

    return {
        "extraction_metadata": metadata,

        "procurement_data": validated_data.model_dump(
            mode="json"
        )
    }


# ==========================================
# 5. MAIN PROGRAM
# ==========================================

def extraction_fingerprint(raw_data, model_name):
    payload = {
        "raw_data": raw_data,
        "model": model_name,
        "prompt": EXTRACTION_PROMPT,
        "schema": ProcurementDocument.model_json_schema(),
        "extractor_hash": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True,
                                    ensure_ascii=False).encode("utf-8")).hexdigest()


def main():
    try:
        model_name = os.getenv("GEMINI_MODEL")
        if not model_name:
            raise ValueError("GEMINI_MODEL not found in .env")
        client = create_client()
        OUTPUT_FOLDER.mkdir(exist_ok=True)
        files = sorted(p for p in INPUT_FOLDER.glob("*.json") if p.is_file())
        if not files:
            raise FileNotFoundError(f"No JSON files in {INPUT_FOLDER}")
    except Exception as error:
        print("Setup failed:", error)
        return 1

    successful, skipped, failed = [], [], []
    print("PROCUREPILOT AI EXTRACTION")
    print("Model:", model_name)
    print("Documents found:", len(files))

    for input_file in files:
        print("\nProcessing:", input_file.name)
        output_file = OUTPUT_FOLDER / (input_file.stem + "_structured.json")
        temp_file = output_file.with_suffix(".tmp")
        try:
            raw_data = json.loads(input_file.read_text(encoding="utf-8"))
            fingerprint = extraction_fingerprint(raw_data, model_name)
            if output_file.exists():
                try:
                    existing = json.loads(output_file.read_text(encoding="utf-8"))
                    validated = ProcurementDocument.model_validate(existing["procurement_data"])
                    if (existing["extraction_metadata"].get("input_fingerprint") == fingerprint
                            and validated.document_name == raw_data["document"]):
                        print("Skipped: unchanged, schema-valid output exists.")
                        skipped.append(input_file.name)
                        continue
                except Exception:
                    pass  # Regenerate invalid or outdated output.
                # Keep previous output as a backup, not an active result.
                output_file.replace(output_file.with_suffix(".json.bak"))

            result = extract_document(raw_data, client, model_name)
            result["extraction_metadata"]["input_fingerprint"] = fingerprint
            temp_file.write_text(json.dumps(result, indent=4, ensure_ascii=False),
                                 encoding="utf-8")
            temp_file.replace(output_file)
            successful.append(input_file.name)
            print("Extraction successful!")
            print("Saved to:", output_file)
            print("Materials extracted:", len(result["procurement_data"]["materials"]))
            print(json.dumps(result["extraction_metadata"], indent=4))
        except Exception as error:
            failed.append(input_file.name)
            print("Extraction failed:", type(error).__name__, error)
            temp_file.unlink(missing_ok=True)
            # Do not treat an older output as current after a failed run.
            if output_file.exists():
                output_file.replace(output_file.with_suffix(".json.bak"))

    print("\n" + "=" * 45)
    print("EXTRACTION SUMMARY")
    print("Successful:", len(successful), successful)
    print("Skipped:", len(skipped), skipped)
    print("Failed:", len(failed), failed)
    print("Evidence verification is pending.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

 
 