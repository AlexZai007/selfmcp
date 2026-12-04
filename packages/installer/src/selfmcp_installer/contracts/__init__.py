"""M5 installer contracts (ADR 0061). Only the M5 foundation edits this package; the
workstreams import from here."""

from selfmcp_installer.contracts.findings import (
    Finding,
    FindingInvalid,
    FindingKind,
    Sensitivity,
    infer_entry,
)
from selfmcp_installer.contracts.phase import (
    NeedsUser,
    Phase,
    PhaseFailed,
    run_phases,
    status_line,
    step,
)
from selfmcp_installer.contracts.redaction import (
    Detection,
    Redaction,
    RedactionError,
    RedactionMap,
    SecretKind,
    apply,
    precision_recall,
    restore,
)
from selfmcp_installer.contracts.state import (
    SCHEMA_VERSION,
    CleanupGroup,
    ClientRewrite,
    InstallState,
    PhaseRecord,
    StateError,
    StateTooNew,
    Target,
    dump_state,
    load_state,
    merge_server_copy,
)
from selfmcp_installer.contracts.types import (
    CLIENT_IDS,
    PHASE_ORDER,
    ClientId,
    OsName,
    PhaseId,
)
from selfmcp_installer.contracts.ui import (
    Answers,
    AnswersInvalid,
    Choice,
    Form,
    FormField,
    WizardBridge,
    validate_answers,
)

__all__ = [
    "CLIENT_IDS", "PHASE_ORDER", "SCHEMA_VERSION", "Answers", "AnswersInvalid", "Choice",
    "CleanupGroup", "ClientId", "ClientRewrite", "Detection", "Finding", "FindingInvalid",
    "FindingKind", "Form", "FormField", "InstallState", "NeedsUser", "OsName", "Phase",
    "PhaseFailed", "PhaseId", "PhaseRecord", "Redaction", "RedactionError", "RedactionMap",
    "SecretKind", "Sensitivity", "StateError", "StateTooNew", "Target", "WizardBridge",
    "apply", "dump_state", "infer_entry", "load_state", "merge_server_copy",
    "precision_recall", "restore", "run_phases", "status_line", "step", "validate_answers",
]
