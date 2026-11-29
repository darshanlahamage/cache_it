"""Human-readable (Markdown) report from :func:`cachebench.score.score_dir` output."""

from __future__ import annotations

from typing import Any


def _f(x: Any, fmt: str = "{:.2f}") -> str:
    return "—" if x is None else fmt.format(x)


def _pct(x: Any) -> str:
    return "—" if x is None else f"{100 * x:.1f}%"


def to_markdown(report: dict[str, Any]) -> str:
    lines = ["# cachebench report", ""]
    meta = report.get("meta") or {}
    if meta.get("target"):
        lines.append(f"Target: `{'/'.join(meta['target'])}` · runs per scenario: {meta.get('runs')} · "
                     f"METHOD v{report.get('method_version')}")
        lines.append("")
    lines += [
        "| scenario | variant | cost× | reads/write | wasted writes | success | Δ success vs baseline | stale-tool calls | robustness | verdict |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for sc, variants in report["scenarios"].items():
        for v, e in variants.items():
            s = e["summary"]
            ver = e.get("verdict") or {}
            ds = (ver.get("quality_diffs") or {}).get("s")
            ds_txt = "—" if not ds else f"{100 * (ds[0] + ds[1]) / 2:+.1f} pts"
            lines.append(
                f"| {sc} | {v} | {_f(s['M']['mean'])} | {_f(s['RPW']['mean'], '{:.1f}')} | {_pct(s['WW']['mean'])} | "
                f"{_pct(s['s']['mean'])} | {ds_txt} | {_pct(s['q_stale']['mean'])} | {_pct(e.get('RS'))} | "
                f"{ver.get('outcome', 'reference')} |")
    lines.append("")
    cats = report.get("categories") or {}
    if cats:
        variants = [v for v in report.get("variants", []) if v != "baseline"]
        lines.append("## By source of cache breaks")
        lines.append("")
        lines.append("Mean cost multiplier, and scenarios passed, per source the scenarios exercise.")
        lines.append("")
        lines.append("| source | " + " | ".join(variants) + " |")
        lines.append("|---|" + "---|" * len(variants))
        for cat, per_v in cats.items():
            cells = []
            for v in variants:
                c = per_v.get(v)
                cells.append("—" if not c else f"{_f(c['M'])} · {c['passed']}/{c['scenarios']} pass")
            lines.append(f"| {cat} | " + " | ".join(cells) + " |")
        lines.append("")
    lines.append("## Details")
    for sc, variants in report["scenarios"].items():
        for v, e in variants.items():
            if v == "baseline":
                continue
            s, ver = e["summary"], e.get("verdict", {})
            lines.append(f"### {sc} — {v}: {ver.get('outcome')}")
            for r in ver.get("reasons", []):
                lines.append(f"- {r}")
            if s["K_by_event"]:
                kv = ", ".join(f"{ev} {_f(k.get('median'))}" for ev, k in s["K_by_event"].items())
                lines.append(f"- cache kept after event (median): {kv}")
            if s["break_cost_by_section"]:
                top = list(s["break_cost_by_section"].items())[:5]
                lines.append("- break cost by section: " + ", ".join(f"`{k}` {v_:.0f}" for k, v_ in top))
            if s["unexpected_changes"]:
                u = s["unexpected_changes"][0]
                lines.append(f"- unexpected change after `{u['event']}`: {', '.join(u['sections'])}")
            if s["D"]["mean"]:
                lines.append(f"- rebuild drift: {_pct(s['D']['mean'])} of rebuilds changed the prefix")
            lines.append(f"- cost per successful task: {_f(s['CPS']['mean'], '{:.0f}')} (base-input-token units)")
            lines.append("")
    fr = report.get("frontier") or {}
    if len(fr.get("points", {})) > 1:
        lines.append("## Cost–quality frontier")
        lines.append("")
        lines.append("| strategy | mean cost× | mean success | non-dominated |")
        lines.append("|---|---|---|---|")
        for n, (m, s) in sorted(fr["points"].items()):
            lines.append(f"| {n} | {m:.2f} | {100 * s:.1f}% | {'yes' if n in fr['non_dominated'] else 'no'} |")
        lines.append("")
    return "\n".join(lines)


def regression_markdown(res: dict[str, Any]) -> str:
    lines = [f"# cachebench regression check ({res['variant']})", "",
             f"**Result: {'REGRESSION' if res['regressed'] else 'no regression'}**", ""]
    for sc, r in res["scenarios"].items():
        status = "regressed" if r["regressed"] else "ok"
        lines.append(f"- `{sc}`: {status}")
        for f in r["findings"]:
            lines.append(f"  - {f}")
        for i in r["improved"]:
            lines.append(f"  - improved: {i}")
    return "\n".join(lines) + "\n"
