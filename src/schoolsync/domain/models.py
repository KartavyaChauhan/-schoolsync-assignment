from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class Meaning(StrEnum):
    student_id = "student_id"
    student_name = "student_name"
    class_ = "class"
    section = "section"
    date_of_birth = "date_of_birth"
    admission_date = "admission_date"
    house = "house"
    class_teacher = "class_teacher"
    room = "room"
    class_strength = "class_strength"
    date = "date"
    attendance_status = "attendance_status"
    subject = "subject"
    exam = "exam"
    exam_date = "exam_date"
    marks = "marks"
    max_marks = "max_marks"
    remarks = "remarks"
    other = "other"


class ColumnType(StrEnum):
    text = "text"
    integer = "integer"
    decimal = "decimal"
    date = "date"
    boolean = "boolean"


ALLOWED_DATE_FORMATS = frozenset(
    {
        "DD/MM/YYYY",
        "MM/DD/YYYY",
        "DD-MM-YYYY",
        "MM-DD-YYYY",
        "YYYY-MM-DD",
        "DD-Mon-YYYY",
    }
)

AMBIGUOUS_DATE_FORMATS = frozenset(
    {
        "DD/MM/YYYY",
        "MM/DD/YYYY",
        "DD-MM-YYYY",
        "MM-DD-YYYY",
    }
)


class Decision(StrEnum):
    approved = "approved"
    needs_review = "needs_review"
    rejected = "rejected"


class CheckName(StrEnum):
    column_exists = "column_exists"
    type_cast = "type_cast"
    leading_zeros = "leading_zeros"
    date_ambiguous = "date_ambiguous"
    not_empty = "not_empty"
    id_present = "id_present"
    id_not_empty = "id_not_empty"
    id_unique = "id_unique"


DATA_CHECK_NAMES = frozenset(
    {
        CheckName.column_exists,
        CheckName.type_cast,
        CheckName.not_empty,
        CheckName.id_present,
        CheckName.id_not_empty,
        CheckName.id_unique,
    }
)


class ChangeType(StrEnum):
    first_version = "first_version"
    column_added = "column_added"
    column_removed = "column_removed"
    column_renamed = "column_renamed"
    type_widened = "type_widened"
    other = "other"


class JobStatus(StrEnum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


class RejectReason(StrEnum):
    cannot_convert = "cannot_convert"
    empty_not_allowed = "empty_not_allowed"
    duplicate_id = "duplicate_id"


class JoinKind(StrEnum):
    one_to_one = "one_to_one"
    many_to_one = "many_to_one"
    one_to_many = "one_to_many"
    many_to_many = "many_to_many"


class JoinDecision(StrEnum):
    safe = "safe"
    unsafe = "unsafe"


class ColumnSpec(BaseModel):
    source_name: str = Field(min_length=1, max_length=200)
    meaning: Meaning
    type: ColumnType
    format: str | None = None
    can_be_empty: bool
    part_of_id: bool
    empty_values: list[str] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_date_format(self) -> ColumnSpec:
        if self.type == ColumnType.date:
            if not self.format or self.format not in ALLOWED_DATE_FORMATS:
                raise ValueError(
                    f"Column '{self.source_name}' with type 'date' requires a valid format from {sorted(ALLOWED_DATE_FORMATS)}"
                )
        else:
            self.format = None
        return self


def validate_columns_unique(columns: list[ColumnSpec]) -> None:
    seen_sources: set[str] = set()
    seen_meanings: set[Meaning] = set()
    for col in columns:
        if col.source_name in seen_sources:
            raise ValueError(f"Duplicate source_name '{col.source_name}'")
        seen_sources.add(col.source_name)
        if col.meaning in seen_meanings:
            raise ValueError(f"Duplicate meaning '{col.meaning.value}'")
        seen_meanings.add(col.meaning)


class SuggestionInput(BaseModel):
    tenant_id: str | None = None
    dataset: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    columns: list[ColumnSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_columns(self) -> SuggestionInput:
        validate_columns_unique(self.columns)
        return self


class ApprovalColumnOverride(BaseModel):
    source_name: str = Field(min_length=1, max_length=200)
    meaning: Meaning | None = None
    type: ColumnType | None = None
    format: str | None = None
    can_be_empty: bool | None = None
    part_of_id: bool | None = None
    empty_values: list[str] | None = None


class ApprovalInput(BaseModel):
    approved_by: str | None = None
    columns: list[ApprovalColumnOverride] = Field(default_factory=list)


class RowRef(BaseModel):
    source_file: str
    source_row: int


class CheckResult(BaseModel):
    check: CheckName
    column: str | None
    passed: bool
    checked: int
    failed: int
    failure_rate: float
    sample_rows: list[RowRef]


class SuggestionResult(BaseModel):
    suggestion_id: str
    dataset: str
    decision: Decision
    version: int | None
    change_type: ChangeType | None
    checks: list[CheckResult]


class VersionSummary(BaseModel):
    version: int
    change_type: ChangeType
    created_at: datetime


class VersionDetail(BaseModel):
    dataset: str
    version: int
    change_type: ChangeType
    columns: list[ColumnSpec]
    created_at: datetime


class JobInfo(BaseModel):
    job_id: str
    dataset: str
    version: int
    status: JobStatus
    rows_received: int | None = None
    rows_loaded: int | None = None
    rows_rejected: int | None = None
    error: str | None = None


class JoinSide(BaseModel):
    dataset: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    column: Meaning
    version: int | None = None


class JoinCheckRequest(BaseModel):
    left: JoinSide
    right: JoinSide


class JoinCheckResult(BaseModel):
    left_rows: int
    right_rows: int
    left_unique: bool
    right_unique: bool
    match_rate: float
    kind: JoinKind
    double_counts: bool
    decision: JoinDecision


def apply_approval_overrides(
    base_columns: list[ColumnSpec], overrides: list[ApprovalColumnOverride]
) -> list[ColumnSpec]:
    """Merge approval overrides by source_name and validate the resulting columns."""
    by_name = {c.source_name: c.model_copy(deep=True) for c in base_columns}
    for ov in overrides:
        if ov.source_name not in by_name:
            raise ValueError(f"Unknown source_name '{ov.source_name}' in approval overrides")
        col_data = by_name[ov.source_name].model_dump()
        patch = ov.model_dump(exclude_unset=True, exclude={"source_name"})
        for k, v in patch.items():
            if v is not None:
                col_data[k] = v
        by_name[ov.source_name] = ColumnSpec.model_validate(col_data)
    merged = [by_name[c.source_name] for c in base_columns]
    validate_columns_unique(merged)
    return merged


def column_to_storage_dict(col: ColumnSpec) -> dict[str, Any]:
    """Serialize ColumnSpec for JSONB persistence."""
    return col.model_dump(mode="json", exclude_none=True)
