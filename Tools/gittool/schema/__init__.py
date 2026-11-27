"""GitTool v3 typed schemas, error specifications, and envelope definitions."""
from gittool.schema.commands import (
    AbortData,
    BeginData,
    CloseData,
    ContextData,
    DoctorData,
    EditAckData,
    ExplainData,
    GateResult,
    ReviewData,
    ScopeReport,
    StatusData,
    VerifyData,
)
from gittool.schema.envelope import BudgetReport, Envelope, ErrorBody, NextStep, Verdict
from gittool.schema.errors import ErrorClass, ErrorCode, ErrorDef, get_error_def

__all__ = [
    "AbortData",
    "BeginData",
    "BudgetReport",
    "CloseData",
    "ContextData",
    "DoctorData",
    "EditAckData",
    "Envelope",
    "ErrorBody",
    "ErrorClass",
    "ErrorCode",
    "ErrorDef",
    "ExplainData",
    "GateResult",
    "NextStep",
    "ReviewData",
    "ScopeReport",
    "StatusData",
    "Verdict",
    "VerifyData",
    "get_error_def",
]
