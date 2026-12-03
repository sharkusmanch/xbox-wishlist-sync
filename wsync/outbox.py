"""The outbox: each library read's outcome, kept in `state.outbox` for the step that delivers it.

One slot per source: {"generation": iso | None (the last good read), "pushed": iso | None (the generation last
delivered), "failed": {"attempt_at", "stage", "reason"} | None (the last read failed), "reported": iso | None}. The
Microsoft slot also holds "entries" and "completeness" for its pending generation. The reads record here; the
delivery sets "pushed" and "reported". A `reason` is a class-like word, never an exception's text (which can hold
what the job scrubs from its logs)."""

from __future__ import annotations

TA = "xbox-ta"
MICROSOFT = "xbox-microsoft"


def slot(state, source: str) -> dict:
    """The source's record, created empty on first use."""
    return state.outbox.setdefault(source, {"generation": None, "pushed": None, "failed": None, "reported": None})


def read_ok(state, source: str, generation: str, *, entries: list | None = None,
            completeness: dict | None = None) -> None:
    """A good read: its generation (and, for Microsoft, its entries and completeness); any failure is cleared."""
    s = slot(state, source)
    s["generation"] = generation
    if entries is not None:
        s["entries"] = entries
    if completeness is not None:
        s["completeness"] = completeness
    s["failed"] = None


def read_failed(state, source: str, attempt_at: str, stage: str, reason: str) -> None:
    """A failed read: the last good generation and its data stay pending."""
    slot(state, source)["failed"] = {"attempt_at": attempt_at, "stage": stage, "reason": reason}
