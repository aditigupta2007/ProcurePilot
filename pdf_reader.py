
import json
from pathlib import Path
import pymupdf


# MODULE 1: Clean extracted tables

def clean_table(rows):

    if not rows:
        return []

    header = rows[0]

    if header[:2] != [
        "Ref",
        "Description / offered specification"
    ]:
        return [row.copy() for row in rows]

    cleaned = [header.copy()]

    for row in rows[1:]:

        if (
            len(cleaned) > 1
            and len(row) == len(header)
            and len(cleaned[-1]) == len(header)
            and cleaned[-1][0]
            and cleaned[-1][1]
            and not (row[0] or "").strip()
            and (row[1] or "").strip()
            and all(
                not (cell or "").strip()
                for cell in row[2:]
            )
        ):

            cleaned[-1][1] += " " + row[1].strip()

        else:

            cleaned.append(row.copy())

    return cleaned


# MODULE 2: Extract PDF information

def extract_pdf(file_path):

    file_path = Path(file_path)

    result = {
        "document": file_path.name,
        "pages": [],
        "warnings": []
    }

    with pymupdf.open(file_path) as doc:

        if doc.needs_pass:
            raise ValueError("Password-protected PDF")

        for page in doc:

            page_number = page.number + 1

            text = page.get_text(sort=True)

            raw_tables = []
            tables = []

            try:

                for table in page.find_tables().tables:

                    raw_data = table.extract()

                    cleaned_data = clean_table(raw_data)

                    raw_tables.append(raw_data)

                    tables.append(cleaned_data)

            except Exception as error:

                result["warnings"].append(
                    f"Page {page_number}: "
                    f"Table extraction issue: {error}"
                )

            if not tables and text.strip():

                result["warnings"].append(
                    f"Page {page_number}: "
                    "No tables detected; use raw text if needed"
                )

            if not text.strip():

                result["warnings"].append(
                    f"Page {page_number}: "
                    "No readable text; OCR or review needed"
                )

            page_data = {
                "page_number": page_number,
                "text": text,
                "raw_tables": raw_tables,
                "tables": tables
            }

            result["pages"].append(page_data)

    return result


# MODULE 3: Process all PDFs and generate JSON

def main():

    project_folder = Path(__file__).resolve().parent

    input_folder = project_folder / "inputs"

    output_folder = project_folder / "outputs"

    if not input_folder.is_dir():

        print("Error: inputs folder not found:",
              input_folder)

        return

    pdf_files = sorted(
        file for file in input_folder.iterdir()
        if file.is_file()
        and file.suffix.lower() == ".pdf"
    )

    if not pdf_files:

        print("Error: No PDFs found in", input_folder)

        return

    output_folder.mkdir(exist_ok=True)

    for file in pdf_files:

        try:

            result = extract_pdf(file)

            output_file = (
                output_folder / (file.stem + ".json")
            )

            with output_file.open(
                "w", encoding="utf-8"
            ) as f:

                json.dump(
                    result,
                    f,
                    indent=4,
                    ensure_ascii=False
                )

            print("Successfully extracted:", file.name)

            for warning in result["warnings"]:

                print("Warning:", warning)

        except Exception as error:

            print("Error reading:", file.name, "-", error)


# MODULE 4: Start the program

if __name__ == "__main__":

    main()

