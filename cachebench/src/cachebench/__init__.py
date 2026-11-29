"""cachebench — evaluate prompt caching in agent harnesses, cost and quality together."""

from .clock import RealClock, SimClock
from .models import (Event, HarnessAdapter, NotSupported, Scenario, SetupContext, ToolCall, Turn,
                     TurnResult)
from .recorder import Recorder, read_log
from .runner import run_scenarios
from .scenario import load_scenario, load_scenarios
from .score import check_regression, score_dir

__version__ = "0.1.0"

__all__ = [
    "Event", "HarnessAdapter", "NotSupported", "RealClock", "Recorder", "Scenario", "SetupContext", "SimClock",
    "ToolCall", "Turn", "TurnResult", "check_regression", "load_scenario", "load_scenarios", "read_log",
    "run_scenarios", "score_dir",
]
