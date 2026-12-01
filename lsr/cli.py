"""Command-line teaching tool for the link-state replay.

Examples
--------
    python -m lsr.cli topologies
    python -m lsr.cli replay --scenario cross --design sync
    python -m lsr.cli compare --scenario cross
    python -m lsr.cli search --scenario cross --kind lost
    python -m lsr.cli guard --scenario cross --link x1 r1
    python -m lsr.cli report            # full teaching report, deterministic
"""

from __future__ import annotations

import argparse
import itertools
import sys
from typing import Optional, Sequence

from .diagnostics import (
    cost_rows,
    minimal_sequences,
    render_minimal,
    stale_message_demo,
    summarize_designs,
    summary_invariant_holds,
    summary_lifecycle,
    version_guard_effect,
)
from .engine import (
    Delta,
    Fault,
    ReplayResult,
    default_node_orders,
    replay_events,
    run_outage_then_recovery,
    run_script,
    shortest_witness,
)
from .model import ModelError, Topology
from .scenarios import SCENARIOS, cross_domain, cross_domain_two_fault, diamond, diamond_single_fault


def _scenario(name: str) -> Topology:
    try:
        factory = SCENARIOS[name]
    except KeyError:
        raise SystemExit(
            f"unknown scenario {name!r}; choose from {', '.join(sorted(SCENARIOS))}"
        )
    return factory()  # type: ignore[operator]


def _fault(scenario: str) -> Fault:
    if scenario == "cross":
        return cross_domain_two_fault()
    if scenario == "diamond":
        return diamond_single_fault()
    raise SystemExit(
        f"scenario {scenario!r} has no scripted fault (try: cross, diamond)"
    )


def _print_result(title: str, result: ReplayResult, *, show_steps: int = 0,
                  show_paths: bool = False) -> None:
    print(f"\n== {title}")
    print(f"  {result.label()}")
    if show_steps:
        for step in result.steps[:show_steps]:
            print(f"    {step.label()}")
        if len(result.steps) > show_steps:
            print(f"    ... {len(result.steps) - show_steps} more steps")
    for summary in result.summaries:
        flag = ""
        if summary.stale:
            flag = "  STALE (advertised, physically unreachable)"
        elif summary.missing:
            flag = "  MISSING (withdrawn, physically reachable)"
        print(f"    {summary.label()}{flag}")
    if show_paths:
        for path in result.paths:
            if path.status != "ok" or path.half_link:
                print(f"    {path.label()}")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_topologies(_: argparse.Namespace) -> int:
    for name, factory in sorted(SCENARIOS.items()):
        topo = factory()  # type: ignore[operator]
        print(f"{name:8s} {topo.summarize()}")
        for link in topo.links:
            print(f"           {link.key} metric={link.metric}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    topo = _scenario(args.scenario)
    print(f"topology: {args.scenario} -- {topo.summarize()}")
    if args.scenario in ("cross", "diamond"):
        fault = _fault(args.scenario)
        print(f"fault:    {fault.name}")
        print("  outage  : " + ", ".join(e.label() for e in fault.outage))
        print("  recovery: " + ", ".join(e.label() for e in fault.recovery))
        outage, recovery = run_outage_then_recovery(topo, fault, args.design)
        _print_result("outage", outage, show_steps=args.steps, show_paths=args.paths)
        _print_result("recovery", recovery, show_steps=args.steps, show_paths=args.paths)
        print(f"\n  recovery converged cleanly: {recovery.converged_cleanly}")
    else:
        # generic: bring every link down in one direction
        deltas = [Delta(link.u, link.v, False, 1) for link in topo.links]
        result = run_script(topo, deltas, args.design)
        _print_result("single-direction outage", result, show_steps=args.steps,
                      show_paths=args.paths)
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    topo = _scenario(args.scenario)
    fault = _fault(args.scenario)
    rows = cost_rows(topo, fault, max_event_orders=args.max_orders)
    print(f"scenario: {args.scenario}; {fault.name}")
    print(f"{len(rows)} runs (event orders x drain orders x designs)\n")
    for row in rows[: args.show]:
        print("  " + row.label())
    if len(rows) > args.show:
        print(f"  ... {len(rows) - args.show} more")
    print("\nsummary:")
    for summary in summarize_designs(rows):
        print("  " + summary.label())
        print(f"    cheapest: {summary.best.label()}")
        print(f"    priciest: {summary.worst.label()}")
    sync = next((s for s in summarize_designs(rows) if s.design == "sync"), None)
    inc = next((s for s in summarize_designs(rows) if s.design == "incremental"), None)
    if sync and inc and sync.mean_cost:
        ratio = inc.mean_cost / sync.mean_cost
        print(
            f"\nstep-by-step publication costs {ratio:.2f}x the atomic design "
            f"on this fault ({inc.mean_cost:.0f} vs {sync.mean_cost:.0f})"
        )
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    topo = _scenario(args.scenario)
    fault = _fault(args.scenario)
    witness = shortest_witness(
        topo, fault, design=args.design, kind=args.kind,
        node_orders=default_node_orders(topo),
    )
    print(f"scenario: {args.scenario}; design={args.design}; looking for {args.kind}")
    if witness is None:
        print("  no such sequence found")
        return 0
    print(witness.render())
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    topo = _scenario(args.scenario)
    u, v = args.link
    print(f"scenario: {args.scenario}; replaying up({u}->{v}@v2) then down({u}->{v}@v1)")
    for label, usable, lost in stale_message_demo(topo, u, v):
        print(f"  {label:20s} {v}->{u} usable={usable}  lost={lost}")
    effect = version_guard_effect(topo, u, v)
    print("\n" + (effect or "no observable difference on this topology"))
    return 0


def cmd_minimal(args: argparse.Namespace) -> int:
    topo = _scenario(args.scenario)
    fault = _fault(args.scenario)
    print(render_minimal(topo, fault, args.design))
    return 0


def cmd_report(_: argparse.Namespace) -> int:
    """Deterministic full report; the same output is used by the tests."""
    print("LINK-STATE ROUTING TEACHING REPORT")
    print("=" * 72)

    print("\n1. Topologies")
    for name, factory in sorted(SCENARIOS.items()):
        topo = factory()  # type: ignore[operator]
        print(f"   {name:8s} {topo.summarize()}")

    print("\n2. Two local faults on the cross-domain topology")
    topo = cross_domain()
    fault = cross_domain_two_fault()
    print(f"   fault: {fault.name}")
    print("   outage:   " + ", ".join(e.label() for e in fault.outage))
    print("   recovery: " + ", ".join(e.label() for e in fault.recovery))
    for design in ("sync", "incremental"):
        outage, recovery = run_outage_then_recovery(topo, fault, design)
        print(f"\n   [{design}]")
        print(f"     outage  : {outage.stats.label()}")
        print(f"     recovery: {recovery.stats.label()}")
        print(f"     recovered cleanly: {recovery.converged_cleanly}")
        print(f"     summaries hold their invariant: {summary_invariant_holds(recovery)}")
        for line in summary_lifecycle(recovery)[:4]:
            print(f"     {line}")

    print("\n3. Shortest local update orders that expose a defect")
    for design in ("sync", "incremental"):
        found = minimal_sequences(topo, fault, design=design)
        for kind, witness in found.items():
            if witness is None:
                print(f"   [{design}] {kind:13s}: none")
            else:
                print(
                    f"   [{design}] {kind:13s}: step {witness.step} "
                    f"({witness.phase} phase) via {witness.sequence[0]}"
                )

    print("\n4. Loop witness on the diamond")
    dia = diamond()
    dfault = diamond_single_fault()
    for design in ("sync", "incremental"):
        witness = shortest_witness(dia, dfault, design=design, kind="loop")
        if witness:
            print(f"   [{design}] {witness.render().splitlines()[0]}")
            for row in witness.snapshot.loops[:2]:
                print(f"             {row}")

    print("\n5. Convergence cost: atomic swap vs step-by-step publication")
    rows = cost_rows(topo, fault, max_event_orders=24)
    for summary in summarize_designs(rows):
        print(f"   {summary.label()}")
    sync = next(s for s in summarize_designs(rows) if s.design == "sync")
    inc = next(s for s in summarize_designs(rows) if s.design == "incremental")
    print(
        f"   -> step-by-step costs {inc.mean_cost / sync.mean_cost:.2f}x "
        f"the atomic design over {sync.runs} matched runs"
    )

    print("\n6. Message reordering and the version guard")
    for link in (("x1", "r1"), ("r1", "r2")):
        effect = version_guard_effect(topo, *link)
        print(f"   {link[0]}->{link[1]}: {effect or 'no difference'}")

    print("\n7. Checks")
    checks = [
        ("every recovery converges cleanly (sync)", _clean_run(topo, fault, "sync")),
        ("every recovery converges cleanly (step)", _clean_run(topo, fault, "incremental")),
        ("summaries only while physically reachable", _summaries_ok(topo, fault)),
        ("half-links never forwarded by SPF", _no_half_forwarding(topo, fault)),
    ]
    for label, ok in checks:
        print(f"   [{'ok' if ok else 'FAIL'}] {label}")
    return 0 if all(ok for _, ok in checks) else 1


def _clean_run(topo: Topology, fault: Fault, design: str) -> bool:
    for order in itertools.islice(itertools.permutations(fault.recovery_events()), 8):
        result = replay_events(topo, fault, design, list(order))
        if not result.converged_cleanly:
            return False
    return True


def _summaries_ok(topo: Topology, fault: Fault) -> bool:
    for design in ("sync", "incremental"):
        for order in itertools.islice(itertools.permutations(fault.recovery_events()), 8):
            result = replay_events(topo, fault, design, list(order))
            if not summary_invariant_holds(result):
                return False
    return True


def _no_half_forwarding(topo: Topology, fault: Fault) -> bool:
    for order in itertools.islice(itertools.permutations(fault.recovery_events()), 8):
        result = replay_events(topo, fault, "sync", list(order))
        if any(p.status == "ok" and p.half_link for p in result.paths):
            return False
    return True


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lsr",
        description="Link-state routing teaching tool with fault replay and order search.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    topo = sub.add_parser("topologies", help="list built-in scenarios")
    topo.set_defaults(func=cmd_topologies)

    replay = sub.add_parser("replay", help="replay a scenario's faults")
    replay.add_argument("--scenario", default="cross", choices=sorted(SCENARIOS))
    replay.add_argument("--design", default="sync", choices=["sync", "incremental"])
    replay.add_argument("--steps", type=int, default=8, help="how many steps to show")
    replay.add_argument("--paths", action="store_true", help="show anomalous paths")
    replay.set_defaults(func=cmd_replay)

    compare = sub.add_parser("compare", help="compare atomic vs step-by-step publication")
    compare.add_argument("--scenario", default="cross", choices=["cross", "diamond"])
    compare.add_argument("--max-orders", type=int, default=24)
    compare.add_argument("--show", type=int, default=12)
    compare.set_defaults(func=cmd_compare)

    search = sub.add_parser("search", help="find the shortest anomalous local order")
    search.add_argument("--scenario", default="cross", choices=["cross", "diamond"])
    search.add_argument("--design", default="sync", choices=["sync", "incremental"])
    search.add_argument(
        "--kind", default="lost",
        choices=["lost", "loop", "half-link", "stale-summary", "any"],
    )
    search.set_defaults(func=cmd_search)

    guard = sub.add_parser("guard", help="show what the per-half version guard prevents")
    guard.add_argument("--scenario", default="cross", choices=sorted(SCENARIOS))
    guard.add_argument("--link", nargs=2, metavar=("U", "V"), required=True)
    guard.set_defaults(func=cmd_guard)

    minimal = sub.add_parser("minimal", help="render shortest witnesses per anomaly kind")
    minimal.add_argument("--scenario", default="diamond", choices=["cross", "diamond"])
    minimal.add_argument("--design", default="sync", choices=["sync", "incremental"])
    minimal.set_defaults(func=cmd_minimal)

    report = sub.add_parser("report", help="full teaching report")
    report.set_defaults(func=cmd_report)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ModelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
