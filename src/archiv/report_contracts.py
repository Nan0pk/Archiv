"""Versioned report-generation and rendering contracts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from archiv.contracts import Citation, FileEvidence, StrictModel

REQUIRED_REPORT_SECTIONS = ("Executive Summary", "Findings", "Source Appendix", "Provenance")


class ReportStatus(StrEnum):
    """Terminal report-generation states."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ReportSource(StrictModel):
    """One numbered source included in a generated report."""

    number: int = Field(ge=1)
    citation: Citation
    excerpt: str
    locator_text: str


class ReportManifest(StrictModel):
    """Sidecar provenance tying a DOCX to exact Archiv sources."""

    schema_version: str = "1"
    """"2" for findings written by a model, which are held to other rules (see
    `archiv.reports.validation`). A report made before that rule existed keeps its "1"."""
    report_id: str
    title: str
    query: str
    generated_at: str
    docx_path: str
    docx_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    required_sections: list[str] = Field(min_length=1)
    model_identity: str = Field(min_length=1)
    """What produced the prose in this report, in the words the DOCX also shows.

    No default. A default here is how the DOCX came to state "Model identity: disabled"
    on every report generated outside the task runner, regardless of what actually ran --
    a false provenance claim inside a document whose whole purpose is provenance.
    """
    model_provenance: str = Field(min_length=1)
    """Where that model ran: `local-loopback`, `remote-evaluation`, or `none`."""
    sources: list[ReportSource] = Field(min_length=1)
    also_sent: list[Citation] = Field(default_factory=lambda: list[Citation]())
    """Passages the model was given but did not cite. The DOCX lists them too, because a
    report must not hide what was sent, least of all to a computer somewhere else."""


class ReportValidation(StrictModel):
    """Independent package, citation, and rendering validation evidence."""

    valid: bool
    errors: list[str] = Field(default_factory=lambda: list[str]())
    warnings: list[str] = Field(default_factory=lambda: list[str]())
    docx_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    pdf_path: str | None = None
    pdf_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    extracted_text_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    page_count: int = Field(default=0, ge=0)
    page_images: list[FileEvidence] = Field(default_factory=lambda: list[FileEvidence]())


class ReportGenerationResult(StrictModel):
    """Terminal report result; success is derived only from validator evidence."""

    status: ReportStatus
    report_id: str
    docx_path: str
    manifest_path: str
    validation_path: str
    validation: ReportValidation
