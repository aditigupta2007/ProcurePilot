
from pydantic import BaseModel, Field, ConfigDict
from typing import Literal


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Source evidence
class Evidence(StrictModel):
    document: str
    page: int = Field(ge=1)
    row: str | None = None
    source_text: str


# Individual extracted information
class Fact(StrictModel):
    field_name: str
    value: str | None = None
    unit: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    needs_review: bool


# Individual material
class Material(StrictModel):
    item_reference: str | None = None
    description: str
    evidence: list[Evidence]

    technical_specs: list[Fact]
    quantity_details: list[Fact]
    price_details: list[Fact]


# Complete procurement document
class ProcurementDocument(StrictModel):
    document_name: str

    document_type: Literal[
        "BOQ", "Quotation", "Unknown"
    ]

    document_details: list[Fact]
    materials: list[Material]
    price_summary: list[Fact]
    commercial_terms: list[Fact]
    procurement_requirements: list[Fact]
    warnings: list[str]


if __name__ == "__main__":
    print("Procurement schema loaded successfully!")
