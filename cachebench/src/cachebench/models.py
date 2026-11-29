"""Core data types shared by the runner, adapters and scorers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, Union, runtime_checkable

if TYPE_CHECKING:
    from .clock import Clock
    from .recorder import Recorder

METHOD_VERSION = "0.2"


class NotSupported(Exception):
    """Raised by an adapter for an event its harness has no concept of.
    The scenario is then reported as N/A rather than failed."""


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    valid_args: bool | None = None
    """Leave ``None`` to let cachebench check required arguments against the schema."""
    rejected: bool = False
    """True if the executor refused the call (e.g. the tool wasn't allowed)."""


@dataclass
class TurnResult:
    answer: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


@dataclass
class Event:
    type: str
    params: dict[str, Any]
    allowed: list[str] | None
    step_index: int
    rebase_expected: bool = False

    def as_log(self) -> dict[str, Any]:
        return {"type": self.type, "step": self.step_index, "allowed": self.allowed,
                **{k: v for k, v in self.params.items() if k not in ("tool", "tools") or isinstance(v, str)}}


@dataclass
class Turn:
    text: str
    expect: dict[str, Any]
    step_index: int
    agent_type: str = "main"


Step = Union[Turn, Event]


@dataclass
class Scenario:
    id: str
    version: int
    description: str
    setup: dict[str, Any]
    steps: list[Step]
    checks: dict[str, Any]
    path: Path | None = None
    base_id: str | None = None
    """For fuzzed variants: the scenario they were derived from."""
    category: str = "other"
    """Which source of cache breaks this scenario exercises (see scenario.CATEGORIES)."""

    @property
    def key(self) -> str:
        return f"{self.id}@{self.version}"


@dataclass
class SetupContext:
    """Everything an adapter needs to start a session."""

    scenario: Scenario
    variant: str
    run_index: int
    recorder: "Recorder"
    clock: "Clock"
    target: tuple[str, str, str] | None
    system_prompt: str
    tools: list[dict[str, Any]]
    workspace: str | None
    fixtures_dir: Path | None


@runtime_checkable
class HarnessAdapter(Protocol):
    def start_session(self, setup: SetupContext) -> str: ...

    def apply_event(self, session_id: str, event: Event) -> None: ...

    def run_turn(self, session_id: str, user_message: str) -> TurnResult: ...
