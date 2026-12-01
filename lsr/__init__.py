"""Link-state routing teaching tool.

The package is split into four layers:

``model``
    Static topology, the SPF view (``TopoView``) and the forwarding view
    (``FwdView``).  The two views are deliberately separate.
``routing``
    Route computation: node routes, cross-domain summary routes and the
    area-border default route.
``engine``
    The replay: per-node inboxes, flooding, version guards, the two
    publication designs and the exhaustive order search.
``diagnostics``
    Higher-level questions: shortest defect witnesses, cost comparison,
    summary lifecycle audit.

Run ``python -m lsr report`` for the guided tour, or ``python -m lsr --help``
for the individual commands.
"""

from .engine import (
    Fault,
    LinkEvent,
    Replay,
    ReplayResult,
    default_node_orders,
    replay_events,
    run_outage_then_recovery,
    run_script,
    search_orders,
    shortest_witness,
)
from .model import FwdView, Link, ModelError, Topology, TopoView
from .routing import DEFAULT_PREFIX, SUMMARY_SUFFIX, compute_rib, summary_prefix
from .scenarios import (
    SCENARIOS,
    cross_domain,
    cross_domain_two_fault,
    diamond,
    diamond_single_fault,
    line_three,
    ring_four,
)

__all__ = [
    "Fault",
    "LinkEvent",
    "Replay",
    "ReplayResult",
    "default_node_orders",
    "replay_events",
    "run_outage_then_recovery",
    "run_script",
    "search_orders",
    "shortest_witness",
    "FwdView",
    "Link",
    "ModelError",
    "Topology",
    "TopoView",
    "DEFAULT_PREFIX",
    "SUMMARY_SUFFIX",
    "compute_rib",
    "summary_prefix",
    "SCENARIOS",
    "cross_domain",
    "cross_domain_two_fault",
    "diamond",
    "diamond_single_fault",
    "line_three",
    "ring_four",
]
