"""What an action is, and the strict patterns its parameters must match."""
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

PATTERNS = {
    "product_id": r"TP_[A-Z0-9]+(?:_[A-Z0-9]+){1,4}",
    "job_id": r"MED_[A-Z]+_\d{4}",
    "node": r"MSC-[A-Z]{3}-\d{2}",
    "seq": r"\d{6}",
    "batch_id": r"RT_\d{4}_\d{2}",
    "change_id": r"PCR-\d{6}",
    "payment_id": r"PAY-\d{8}",
    "note_id": r"CN-\d{6}",
    "run_id": r"BR_\d{6}_C\d{2}",
    "discount_code": r"DISC_[A-Z0-9]+(?:_[A-Z0-9]+){0,3}",
}


class PreconditionFailed(Exception):
    """The billing data does not support running this action."""


@dataclass
class Preview:
    affected_rows: int
    summary: str
    before: list = field(default_factory=list)  # before-image of rows to change

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.before, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Action:
    key: str
    title: str
    risk: str  # low | medium | high
    params: tuple[str, ...]
    preview: Callable
    apply: Callable
    verify: Callable
    sql: str  # shown to approvers; documentation of what apply() does


APPROVALS_BY_RISK = {"low": 0, "medium": 1, "high": 2}


def check_params(action: Action, params: dict) -> dict:
    if set(params) != set(action.params):
        raise PreconditionFailed(f"{action.key} needs exactly {list(action.params)}")
    for k, v in params.items():
        if not isinstance(v, str) or not re.fullmatch(PATTERNS[k], v):
            raise PreconditionFailed(f"parameter {k} is malformed")
    return params
