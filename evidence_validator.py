"""ProcurePilot: offline citation/quotation checks. No API calls.
Checks evidence presence and row association, not technical truth or completeness.
"""
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value)).split()).casefold()


def contains(source, quote):
    q = normalize(quote)
    if not q:
        return False
    return bool(re.search(r"(?<!\w)" + re.escape(q) + r"(?!\w)", normalize(source)))


def value_present(value, source):
    """Conservative literal check, allowing equivalent numeric formatting."""
    if value is None:
        return False
    v = normalize(value)
    try:
        num = Decimal(v.replace(",", ""))
        if not num.is_finite():
            return False
        tokens = re.findall(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?(?!\w|\.\d)", normalize(source))
        return any(Decimal(t.replace(",", "")) == num for t in tokens)
    except InvalidOperation:
        return contains(source, value)


def material_rows(page, reference):
    """Find row text by the actual item reference, including wrapped raw rows."""
    found = []
    for key in ("raw_tables", "tables"):
        for table in page.get(key, []):
            for i, row in enumerate(table):
                if not row or normalize(row[0]) != normalize(reference):
                    continue
                pieces = [str(c) for c in row if c is not None and str(c).strip()]
                # Include recognized description continuation only.
                for following in table[i + 1:]:
                    if (len(following) == len(row) and len(row) > 1
                            and not following[0] and following[1]
                            and all(not c for c in following[2:])):
                        pieces.append(str(following[1]))
                    else:
                        break
                found.append(" ".join(pieces))
    return found


def validate_document(raw, structured):
    """Reusable function: two dictionaries in, structured validation report out."""
    data = structured["procurement_data"]
    name = raw["document"]
    if data["document_name"] != name:
        raise ValueError("Raw and structured document names do not match")
    pages = {p["page_number"]: p for p in raw["pages"]}
    checks = []

    def check_evidence(ev, path, reference=None):
        quote = ev.get("source_text", "")
        page = pages.get(ev.get("page"))
        status = "not_found"
        notes = []
        if ev.get("document") != name:
            status = "wrong_document"
        elif page is None:
            status = "wrong_page"
        elif reference is not None:
            rows = material_rows(page, reference)
            if any(contains(row, quote) for row in rows):
                status = "row_match"
            elif contains(page.get("text", ""), quote):
                status = "page_only"
                notes.append("Quote exists on page but could not be tied to the item row.")
            if ev.get("row") is not None and str(ev["row"]) != str(reference):
                notes.append("AI row label differs from item reference; use source row match, not AI label.")
        else:
            if contains(page.get("text", ""), quote):
                status = "page_match"
            elif any(contains(" ".join(str(c) for c in row if c is not None), quote)
                     for table in page.get("tables", []) for row in table):
                status = "page_match"
        entry = {"path": path, "item_reference": reference, "evidence": ev,
                 "status": status, "notes": notes}
        checks.append(entry)
        return entry

    facts = []

    def walk(obj, path="procurement_data", ref=None):
        if isinstance(obj, dict):
            if "item_reference" in obj:
                ref = obj["item_reference"]
            if "evidence" in obj:
                evidence = obj["evidence"]
                entries = [check_evidence(e, path, ref) for e in evidence]
                supported = [e for e in entries if e["status"] in ("row_match", "page_match")]
                if "field_name" in obj:
                    value = obj.get("value")
                    if value is None:
                        state = "unknown"
                    elif not supported:
                        state = "review_evidence"
                    elif any(e["status"] not in ("row_match", "page_match") for e in entries):
                        state = "review_evidence"
                    elif not any(value_present(value, e["evidence"].get("source_text", "")) for e in supported):
                        state = "review_value"
                    else:
                        state = "literal_value_found"
                    facts.append({"path": path, "item_reference": ref,
                                  "field_name": obj["field_name"], "value": value,
                                  "status": state,
                                  "needs_review": state != "literal_value_found" or obj.get("needs_review", False)})
                elif not supported:
                    facts.append({"path": path, "item_reference": ref, "field_name": "material_description",
                                  "value": obj.get("description"), "status": "review_evidence", "needs_review": True})
            for k, v in obj.items():
                if k != "evidence":
                    walk(v, f"{path}.{k}", ref)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]", ref)

    walk(data)
    from collections import Counter
    evidence_counts = dict(Counter(c["status"] for c in checks))
    fact_counts = dict(Counter(f["status"] for f in facts))
    return {
        "document": name,
        "evidence_counts": evidence_counts,
        "fact_counts": fact_counts,
        "total_evidence": len(checks),
        "total_facts": len(facts),
        "citation_checks_passed": bool(checks) and all(c["status"] in ("row_match", "page_match") for c in checks),
        "human_review_required": True,
        "limitations": ["Literal source matches do not prove semantic correctness, certificate authenticity, or completeness.",
                        "Unverified or unknown fields must not be treated as approved or zero."],
        "evidence_checks": checks,
        "fact_checks": facts,
    }


def main():
    raw_dir = ROOT / "outputs"
    structured_dir = ROOT / "structured_outputs"
    report_dir = ROOT / "validation_outputs"
    report_dir.mkdir(exist_ok=True)
    files = sorted(structured_dir.glob("*_structured.json"))
    if not files:
        print("No structured JSON files found in", structured_dir)
        return 1
    failures = 0
    for file in files:
        try:
            structured = json.loads(file.read_text(encoding="utf-8"))
            raw_file = raw_dir / (file.stem.removesuffix("_structured") + ".json")
            raw = json.loads(raw_file.read_text(encoding="utf-8"))
            result = validate_document(raw, structured)
            out = report_dir / (file.stem.replace("_structured", "_validation") + ".json")
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(result["document"], "| evidence:", result["evidence_counts"], "| facts:", result["fact_counts"])
            print("Saved:", out.name)
        except Exception as exc:
            failures += 1
            print("Failed:", file.name, type(exc).__name__, str(exc))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
