"""Walk through the teaching points against the library API.

Run with::

    python -m examples.teaching_walkthrough

Each section prints a short table; the last one must end with ``all checks
passed``.  The script is deterministic (no clock, no randomness).
"""

from __future__ import annotations

from lsr.diagnostics import (
    cost_rows,
    minimal_sequences,
    summarize_designs,
    summary_invariant_holds,
    version_guard_effect,
)
from lsr.engine import default_node_orders, replay_events, run_outage_then_recovery
from lsr.scenarios import cross_domain, cross_domain_two_fault, diamond, diamond_single_fault


def rule(title: str) -> None:
    print(f"\n{title}\n" + "-" * len(title))


def two_views() -> None:
    rule("1. One node, two views, one half-restored link")
    topo = cross_domain()
    # The outage takes down only r1's half of r1--r2.  r2's half stays up, so
    # while r2's FwdView still points across that wire the trace can walk it --
    # but SPF (which needs both halves) must have dropped the link already.
    outage, _ = run_outage_then_recovery(topo, cross_domain_two_fault(), "sync")
    snapshot = next(s for s in outage.snapshots if s.half_links)
    print(f"  {snapshot.label()}")
    for line in snapshot.half_links[:3]:
        print(f"    {line}")
    print("  the SPF view has no usable link while the FwdView can still point at it")


def summary_lifecycle() -> None:
    rule("2. Summaries follow actual reachability")
    topo = cross_domain()
    for design in ("sync", "incremental"):
        _, recovery = run_outage_then_recovery(topo, cross_domain_two_fault(), design)
        print(f"  [{design}] invariant holds: {summary_invariant_holds(recovery)}")
        for summary in recovery.summaries:
            print(f"    {summary.label()}")


def shortest_witnesses() -> None:
    rule("3. Shortest local update order per defect")
    topo = diamond()
    fault = diamond_single_fault()
    for design in ("sync", "incremental"):
        for kind, witness in minimal_sequences(topo, fault, design=design).items():
            where = "none" if witness is None else f"step {witness.step} ({witness.phase})"
            print(f"  [{design:11s}] {kind:13s} {where}")


def reordering() -> None:
    rule("4. Reordering: a delayed down after a newer up")
    topo = cross_domain()
    effect = version_guard_effect(topo, "x1", "r1")
    print("  " + (effect or "no observable difference"))


def cost() -> None:
    rule("5. Atomic swap vs step-by-step publication")
    topo = cross_domain()
    fault = cross_domain_two_fault()
    rows = cost_rows(topo, fault, max_event_orders=8)
    summaries = summarize_designs(rows)
    for summary in summaries:
        print(f"  {summary.label()}")
    sync = next(s for s in summaries if s.design == "sync")
    inc = next(s for s in summaries if s.design == "incremental")
    print(f"  ratio: {inc.mean_cost / sync.mean_cost:.2f}x")


def checks() -> bool:
    rule("6. Checks")
    topo = cross_domain()
    fault = cross_domain_two_fault()
    ok = True
    for design in ("sync", "incremental"):
        for order in default_node_orders(topo):
            result = replay_events(topo, fault, design, fault.recovery_events(),
                                   node_order=order)
            if not result.converged_cleanly:
                ok = False
                print(f"  [FAIL] {design} drain={order} did not converge")
        print(f"  [ok] {design}: every drain order converges cleanly")
    for summary in summarize_designs(cost_rows(topo, fault, max_event_orders=4)):
        print(f"  [ok] {summary.label()}")
    return ok


def main() -> int:
    two_views()
    summary_lifecycle()
    shortest_witnesses()
    reordering()
    cost()
    ok = checks()
    print("\nall checks passed" if ok else "\nchecks FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
