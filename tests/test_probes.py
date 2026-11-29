"""Run the matrix probes against the simulated provider (no network)."""

import importlib.util
from pathlib import Path

from cachebench import SimClock
from cachebench.sim import SimConfig, SimulatedAnthropic, SimulatedAPIError

spec = importlib.util.spec_from_file_location(
    "probe", Path(__file__).resolve().parents[1] / "support-matrix" / "probes" / "probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def transport(**cfg):
    sim = SimulatedAnthropic(SimClock(), SimConfig(latency_s=0, **cfg))

    def send(body, betas):
        try:
            return sim.create({"model": "m", **body})
        except SimulatedAPIError as e:
            raise probe.ProbeHTTPError(e.status, str(e)) from None
    return send


def test_min_prefix_found():
    r = probe.probe_min_prefix(transport(min_prefix=1000))
    assert r["smallest_hit_at_approx_tokens"] in (1024, 2048)


def test_tool_changes_supported_keep_cache():
    for fn in (probe.probe_tool_change_ref, probe.probe_tool_change_value, probe.probe_tool_removal):
        r = fn(transport())
        assert r["accepted"] and r["cache_kept"], r


def test_tool_changes_rejected_surface():
    r = probe.probe_tool_removal(transport(supports_tool_changes=False))
    assert r["accepted"] is False and r["status"] == 400
    r = probe.probe_tool_change_value(transport(supports_inline_tools=False))
    assert r["accepted"] is False
