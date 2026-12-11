"""Connect measured operation evidence to incident reports and live decisions."""
from . import blind_review, diagnostics, dispatches, inventory, observations
from . import tile_layout as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    blind_review.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


ACTIONS = {
    "stage-tactile-map-stock": stage,
    "publish-tactile-map-stock": inventory.publish,
    "measure-tile-inspections": record,
    "recall-tactile-map-layout": recommend,
    "release-map-layout": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    "open-blind-review": blind_review.open_sheet,
    "read-blind-review": blind_review.read_sheet,
    "checkout-blind-review": blind_review.checkout,
    "score-blind-review": blind_review.record_score,
    "seal-blind-review-tile": blind_review.seal_tile,
    "report-blind-review": blind_review.report,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = set()

# Pure reads take no write lock.  Read-back of an opened sheet must stay fast
# while other readers hold their own snapshots.
READ_ACTIONS = {"read-blind-review", "inspect-recommendation", "inspect-release",
                "list-releases", "diagnose-incidents", "incident-history",
                "list-inventory-incidents", "list-measurement-frames",
                "list-measurement-streams", "inspect-measurements-at",
                "compare-measurement-frames", "compare-invariant-residuals",
                "inventory-history"}

