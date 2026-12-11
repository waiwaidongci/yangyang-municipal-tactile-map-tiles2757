"""Blind paired-comparison staging for tactile map tiles.

The blind school reports the participating tiles, how often every tile has to
go on the table, and the two-cell layouts a session can lay out.  A session
sheet assigns two *different physical* tiles to every session.  Each reader
attends one session and reports ``first - second`` (positive means the first
tile was easier to tell apart).  Readings are independent and unbiased with the
unit variance registered on the calibration sheet.

With ``m_uv`` sessions comparing tiles ``u`` and ``v`` the best linear unbiased
estimator of ``mu_p - mu_q`` is the graph potential estimator.  Its variance is
the effective resistance between ``p`` and ``q`` in a unit-conductance
multigraph whose edge multiplicities are ``m_uv``.  A reader may stay away, so
the guaranteed worst case is the largest resistance obtained by deleting one
session.  A sheet is usable only when the session graph stays connected after
deleting any single session; otherwise some pair becomes inestimable.
"""
from collections import Counter
from fractions import Fraction
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import inventory as inputs, tile_layout

SIDES = tile_layout.SIDES
KINDS = ("crossing", "walkway", "entry", "boundary", "plaza")
CALIBRATION = {"mean_error": 0, "variance": 1, "squared_unit": 1}

# Exact search is tiny for operational sizes (a handful of tiles).  The ceiling
# only keeps adversarial inputs from exhausting memory.
MAX_LEAVES = 20000
MAX_NODES = 1000000


# ---------------------------------------------------------------------------
# Exact linear algebra over the session graph.
# ---------------------------------------------------------------------------
def edge(u, v):
    return (u, v) if u < v else (v, u)


def _adjacency(nodes, mult):
    adjacency = {node: [] for node in nodes}
    for (u, v), count in mult.items():
        if count:
            adjacency[u].append(v)
            adjacency[v].append(u)
    return adjacency


def _component(nodes, mult, start):
    adjacency = _adjacency(nodes, mult)
    seen, stack = {start}, [start]
    while stack:
        for other in adjacency[stack.pop()]:
            if other not in seen:
                seen.add(other)
                stack.append(other)
    return [node for node in nodes if node in seen]


def connected(nodes, mult):
    return bool(nodes) and len(_component(nodes, mult, nodes[0])) == len(nodes)


def _laplacian(nodes, mult):
    index = {node: position for position, node in enumerate(nodes)}
    matrix = [[Fraction(0)] * len(nodes) for _ in nodes]
    for (u, v), count in mult.items():
        if not count or u not in index or v not in index:
            continue
        i, j = index[u], index[v]
        matrix[i][i] += count
        matrix[j][j] += count
        matrix[i][j] -= count
        matrix[j][i] -= count
    return matrix, index


def _solve_linear(matrix, vector):
    size = len(vector)
    rows = [list(matrix[row]) + [vector[row]] for row in range(size)]
    for column in range(size):
        pivot = next((row for row in range(column, size) if rows[row][column]), None)
        if pivot is None:
            raise RuntimeError("Singular session graph")
        rows[column], rows[pivot] = rows[pivot], rows[column]
        divisor = rows[column][column]
        rows[column] = [value / divisor for value in rows[column]]
        for row in range(size):
            if row == column or not rows[row][column]:
                continue
            factor = rows[row][column]
            rows[row] = [value - factor * base for value, base in zip(rows[row], rows[column])]
    return [rows[row][-1] for row in range(size)]


def _reduced(matrix, index, sink):
    dropped = index[sink]
    keep = [position for position in range(len(index)) if position != dropped]
    return [[matrix[row][column] for column in keep] for row in keep], keep


def _potential(nodes, mult, source, sink, demand=None):
    if source not in nodes or sink not in nodes:
        return None
    # Solve only inside the component that holds both tiles; tiles isolated by
    # an absent seat do not void contrasts among the rest.
    component = _component(nodes, mult, source)
    if sink not in component:
        return None
    matrix, index = _laplacian(component, mult)
    reduced, keep = _reduced(matrix, index, sink)
    if demand is None:
        vector = [Fraction(1) if position == index[source] else Fraction(0) for position in keep]
    else:
        vector = [demand[node] for node in component for position in (index[node],) if position in keep]
    solution = _solve_linear(reduced, vector)
    values = {node: solution[keep.index(index[node])] for node in component
              if node != sink and index[node] in keep}
    values[sink] = Fraction(0)
    return values


def resistance(nodes, mult, source, sink):
    if source == sink:
        return Fraction(0)
    if source not in nodes or sink not in nodes:
        return None
    values = _potential(nodes, mult, source, sink)
    return None if values is None else values[source] - values[sink]


def _deleted(mult, target):
    trial = dict(mult)
    trial[target] -= 1
    return trial


def worst_bound(nodes, mult, source, sink):
    """Largest estimation variance over every one-session absence.

    Only the component that holds ``source`` and ``sink`` matters, so a tile
    that a seal isolated (perhaps already issued) does not void their contrast.
    """
    worst, seen = Fraction(0), False
    for target, count in sorted(mult.items()):
        if count <= 0:
            continue
        seen = True
        value = resistance(nodes, _deleted(mult, target), source, sink)
        if value is None:
            return None
        worst = max(worst, value)
    if not seen:
        return Fraction(0) if source == sink else None
    return worst


def two_edge_connected(nodes, mult):
    if not connected(nodes, mult):
        return False
    return all(connected(nodes, _deleted(mult, target))
               for target, count in mult.items() if count > 0)


def estimate(nodes, readings, source, sink):
    """BLUE of mu_source - mu_sink from scored readings, or None."""
    if source == sink:
        return Fraction(0)
    mult = Counter()
    demand = {node: Fraction(0) for node in nodes}
    for first, second, score in readings:
        mult[edge(first, second)] += 1
        demand[first] += score
        demand[second] -= score
    values = _potential(nodes, mult, source, sink, demand)
    return None if values is None else values[source] - values[sink]


def ratio(value):
    if value is None:
        return None
    exact = Fraction(value)
    return {"num": exact.numerator, "den": exact.denominator, "value": float(exact)}


def exact(value, field):
    if isinstance(value, dict) and "num" in value and "den" in value:
        return Fraction(int(value["num"]), int(value["den"]))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    return Fraction(str(value))


# ---------------------------------------------------------------------------
# Parsing the teacher's report.
# ---------------------------------------------------------------------------
def _single(value, names, default=None):
    found = [name for name in names if name in value]
    if found[1:]:
        raise ValueError(f"Use only one of {names}")
    return value[found[0]] if found else default


def _participant(raw):
    if not isinstance(raw, dict):
        raise ValueError("A tile needs an object")
    missing = sorted({"id", "kind", "scale", "material", "ports"} - raw.keys())
    if missing:
        raise ValueError(f"Missing tile fields {missing}")
    identity = inputs.token(raw["id"], "tile")
    if raw["kind"] not in KINDS:
        raise ValueError(f"Unsupported tactile map symbol for {identity}")
    ports = raw["ports"]
    if not isinstance(ports, dict):
        ports = dict(zip(SIDES, ports)) if isinstance(ports, (list, tuple)) else ports
    ports = tile_layout.ports(ports)
    return {"id": identity, "kind": raw["kind"],
            "scale": inputs.number(raw["scale"], "scale", 50, 2000),
            "material": inputs.token(raw["material"], "material").lower(),
            "ports": list(ports), "lot": str(raw.get("lot", "")),
            "rotations": list(tile_layout.rotated({"ports": list(ports)}))}


def _as_table(raw):
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, list):
        table = {}
        for row in raw:
            if not isinstance(row, dict) or "id" not in row:
                raise ValueError("catalog rows need identifiers")
            table[str(row["id"])] = row
        return table
    return {}


def _resolve_tiles(raw, catalog, stock):
    if not isinstance(raw, list) or not 2 <= len(raw) <= 12:
        raise ValueError("tiles must list 2-12 participating tiles")
    if all(isinstance(item, str) for item in raw):
        table = _as_table(catalog)
        if not table:
            table = {row["id"]: row for row in (stock or [])}
        entries = []
        for name in raw:
            identity = inputs.token(name, "tile")
            if identity not in table:
                raise ValueError(f"Tile {identity} is not in the supplied stock")
            entries.append(_participant(dict(table[identity]) | {"id": identity}))
    elif all(isinstance(item, dict) for item in raw):
        entries = [_participant(item) for item in raw]
    else:
        raise ValueError("tiles must be all identifiers or all objects")
    identifiers = [item["id"] for item in entries]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("Participating tiles must be distinct")
    return sorted(entries, key=lambda item: item["id"])


def _layout(raw, default_scale, default_material):
    value = dict(raw) if isinstance(raw, dict) else {"cells": raw}
    cells = value.get("cells")
    if not isinstance(cells, list) or len(cells) != 2:
        raise ValueError("A session layout needs exactly two cells")
    scale = inputs.number(value.get("scale", default_scale), "scale", 50, 2000)
    material = inputs.token(value.get("material", default_material), "material").lower()
    stripped = []
    for row in cells:
        if not isinstance(row, dict):
            raise ValueError("Each cell needs an object")
        stripped.append({key: row[key] for key in ("cell", "x", "y", "kind", "fixed_ports") if key in row})
    request = tile_layout.query({"cells": stripped, "scale": scale, "material": material, "limit": 1})
    if any(cell["kind"] not in KINDS for cell in request["cells"]):
        raise ValueError("Unsupported tactile map symbol in a layout")
    first, second = request["cells"]
    delta = (second["x"] - first["x"], second["y"] - first["y"])
    sides = {(-1, 0): 3, (1, 0): 1, (0, -1): 0, (0, 1): 2}
    if delta not in sides:
        raise ValueError("The two cells of a layout must share an edge")
    orientation = sides[delta]
    if delta in ((-1, 0), (0, -1)):
        first, second = second, first
        orientation = (orientation + 2) % 4
    summary = _single(value, ("layout", "name", "id", "session"))
    pattern = {"layout": inputs.token(summary, "layout") if summary is not None else None,
               "first": first, "second": second,
               "first_side": orientation, "second_side": (orientation + 2) % 4,
               "scale": scale, "material": material}
    pattern["signature"] = encode({"first": first, "second": second})
    return pattern


def _stored_patterns(raw):
    patterns = []
    for item in raw:
        for cell in ("first", "second"):
            item[cell]["fixed_ports"] = {int(side): mark
                                         for side, mark in item[cell]["fixed_ports"].items()}
        patterns.append(item)
    return patterns


def _stored_tiles(raw):
    """Restore participating tiles and their rotation tables from JSON."""
    tiles = []
    for item in raw:
        ports = item["ports"]
        if not isinstance(ports, dict):
            ports = dict(zip(SIDES, ports))
        tiles.append(_participant(dict(item) | {"ports": ports}))
    return tiles


def _realizations(pattern, participants):
    first, second = pattern["first"], pattern["second"]
    found = {}
    for left in participants:
        if (left["scale"], left["material"]) != (pattern["scale"], pattern["material"]):
            continue
        if left["kind"] != first["kind"]:
            continue
        for right in participants:
            if right["id"] == left["id"] or right["kind"] != second["kind"]:
                continue
            for turn_left, edges_left in left["rotations"]:
                if any(edges_left[index] != mark for index, mark in first["fixed_ports"].items()):
                    continue
                for turn_right, edges_right in right["rotations"]:
                    if any(edges_right[index] != mark for index, mark in second["fixed_ports"].items()):
                        continue
                    if edges_left[pattern["first_side"]] == edges_right[pattern["second_side"]]:
                        found[(left["id"], right["id"])] = {
                            "layout": pattern["layout"], "first": left["id"], "second": right["id"],
                            "first_rotation": turn_left * 90, "second_rotation": turn_right * 90,
                            "first_seams": list(edges_left), "second_seams": list(edges_right)}
    return found


def _needs(raw, tiles):
    known = [item["id"] for item in tiles]
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = []
        for row in raw:
            if not isinstance(row, dict):
                raise ValueError("appearances must name a tile and a count")
            pairs.append((_single(row, ("tile", "id", "name")),
                          _single(row, ("times", "count", "appearances"))))
    else:
        raise ValueError("appearances must map tile identifiers to counts")
    needs = {identity: 0 for identity in known}
    for name, count in pairs:
        identity = inputs.token(name, "tile")
        if identity not in needs:
            raise ValueError(f"Tile {identity} is not participating")
        needs[identity] += inputs.number(count, "times", 0, 64)
    if any(count == 0 for count in needs.values()):
        raise ValueError("Every participating tile needs at least one table appearance")
    if sum(needs.values()) % 2:
        raise ValueError("The sum of table appearances must be even")
    if sum(needs.values()) // 2 > 64:
        raise ValueError("A sheet may stage at most 64 sessions")
    return needs


def _party(raw, needs):
    if not isinstance(raw, dict):
        raise ValueError("A party request needs an object")
    name = inputs.token(_single(raw, ("name", "party", "id")), "party")
    pair = _single(raw, ("pair",))
    if pair is not None:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("pair must name two tiles")
        first, second = pair
    else:
        first = _single(raw, ("first", "a", "first_tile"))
        second = _single(raw, ("second", "b", "second_tile"))
    first, second = inputs.token(first, "first"), inputs.token(second, "second")
    if first == second:
        raise ValueError("A party needs two different tiles")
    for identity in (first, second):
        if identity not in needs:
            raise ValueError(f"Tile {identity} is not participating")
    cap = _single(raw, ("cap", "max_mse", "limit", "tolerance", "budget"))
    if cap is not None:
        cap = exact(cap, "cap") if isinstance(cap, dict) else Fraction(inputs.number(cap, "cap", 0, 10**9))
        cap = {"num": cap.numerator, "den": cap.denominator}
    return {"name": name, "first": first, "second": second, "cap": cap}


# ---------------------------------------------------------------------------
# Session sheets: search, bounds and realisation.
# ---------------------------------------------------------------------------
def multiplicity(sessions):
    mult = Counter()
    for session in sessions:
        mult[edge(session["first"], session["second"])] += 1
    return mult


def _cap(party):
    value = party["cap"]
    return None if value is None else exact(value, "cap")


def _over(party, value):
    cap = _cap(party)
    if cap is None or value is None:
        return Fraction(0)
    return max(Fraction(0), value - cap)


def _design_key(nodes, mult, parties):
    """Pareto-first order: sorted excesses, their total, then the tightest bound.

    Lexicographic comparison of the descending excess vector is Pareto-optimal:
    no sheet can lower one party's excess without raising another's.  When both
    caps are met the remaining term keeps the promised bounds as tight as the
    required table appearances allow.
    """
    worsts, overs = [], []
    for party in parties:
        value = worst_bound(nodes, mult, party["first"], party["second"])
        worsts.append(Fraction(0) if value is None else value)
        overs.append(_over(party, value))
    ordered = tuple(sorted(overs, reverse=True))
    return (ordered, sum(overs), max(worsts or [Fraction(0)])), overs, worsts


def _design_report(nodes, mult, parties, active=None):
    active = list(nodes) if active is None else list(active)
    pairs = [{"first": source, "second": sink,
              "bound": ratio(worst_bound(nodes, mult, source, sink))}
             for index, source in enumerate(active) for sink in active[index + 1:]]
    claims = []
    for party in parties:
        value = worst_bound(nodes, mult, party["first"], party["second"])
        ceiling = _cap(party)
        claims.append({"name": party["name"], "first": party["first"], "second": party["second"],
                       "cap": None if ceiling is None else ratio(ceiling),
                       "bound": ratio(value), "excess": ratio(_over(party, value)),
                       "within_cap": ceiling is None or (value is not None and value <= ceiling)})
    feasible = all(item["within_cap"] for item in claims)
    return {"parties": claims, "pairs": pairs, "feasible": feasible,
            "max_excess": ratio(max((_over(party, worst_bound(nodes, mult, party["first"],
                                                              party["second"]))
                                     for party in parties), default=Fraction(0)))}


def _allowed(patterns, participants):
    allowed = {}
    for pattern in patterns:
        for pair, detail in _realizations(pattern, participants).items():
            allowed.setdefault(edge(*pair), []).append(detail)
    for details in allowed.values():
        details.sort(key=lambda item: (item["layout"] or "", item["first"], item["second"]))
    return allowed


def _degree(mult, node):
    return sum(count for (u, v), count in mult.items() if node in (u, v))


def _enumerate(nodes, allowed, parties, base, seats, lower, upper, accept=None):
    """Choose ``seats`` session edges within per-tile appearance bounds.

    ``lower`` must be met and ``upper`` respected; ``base`` holds edges already
    claimed by issued sessions.  Each candidate is ranked by the Pareto-first
    key in ``_design_key`` and must pass ``accept`` (default: the sheet stays
    connected after any single session is removed).
    """
    edges = sorted(allowed)
    degree = {node: 0 for node in nodes}
    chosen = Counter()
    budget = {"leaves": 0, "nodes": 0, "stop": False}
    best = {"key": None, "design": None}
    total = seats
    base_edges = Counter(base)
    if accept is None:
        def accept(active, combined):
            return len(active) >= 2 and two_edge_connected(active, combined)

    def consider():
        combined = Counter(base_edges)
        combined.update(chosen)
        active = [node for node in nodes if _degree(combined, node) > 0]
        if not accept(active, combined):
            return
        key, _, _ = _design_key(active, combined, parties)
        if best["key"] is None or key < best["key"]:
            best["key"], best["design"] = key, Counter(chosen)

    def dfs(index, used):
        if budget["stop"]:
            return
        budget["nodes"] += 1
        if budget["nodes"] > MAX_NODES:
            budget["stop"] = True
            return
        if used == total:
            if all(lower.get(node, 0) <= degree[node] <= upper.get(node, 2 * total)
                   for node in nodes):
                budget["leaves"] += 1
                consider()
                if budget["leaves"] >= MAX_LEAVES:
                    budget["stop"] = True
            return
        if index == len(edges):
            return
        first, second = edges[index]
        available = total - used
        ceiling = min(upper.get(first, 2 * total) - degree[first],
                      upper.get(second, 2 * total) - degree[second], available)
        for count in range(0, ceiling + 1):
            degree[first] += count
            degree[second] += count
            if count:
                chosen[(first, second)] += count
            dfs(index + 1, used + count)
            if count:
                chosen[(first, second)] -= count
                if chosen[(first, second)] <= 0:
                    del chosen[(first, second)]
            degree[first] -= count
            degree[second] -= count
            if budget["stop"]:
                return

    dfs(0, 0)
    return best["design"]


def _build_sessions(design, allowed, labels=None):
    sessions = []
    for pair in sorted(design):
        details = allowed[pair]
        for position in range(design[pair]):
            sessions.append(dict(details[position % len(details)]))
    sessions.sort(key=lambda item: (item["first"], item["second"], item["layout"] or ""))
    labels = list(labels or [])
    for position, item in enumerate(sessions):
        item["session"] = labels[position] if position < len(labels) else f"S{position + 1}"
    return sessions


def _solve(patterns, participants, needs, parties, base=None, sealed=()):
    """Design the sheet, either exact counts or a feasible sealed-tile swap.

    At open time ``sealed`` is empty and every tile must reach its exact count
    under the one-absence robustness rule.  After a seal the school only needs
    the remaining seats filled with usable tiles and the originally promised
    party bounds kept; the swapped sheet may leave an already-issued sealed
    tile as a leaf, so a softer acceptance test applies.
    """
    allowed = _allowed(patterns, participants)
    for identity in sealed:
        for pair in list(allowed):
            if identity in pair:
                del allowed[pair]
    nodes = [item["id"] for item in participants]
    base = Counter(base or {})
    seats = sum(needs.values()) // 2

    def accept(active, combined):
        return all(_party_bound(combined, nodes, party) is not None for party in parties)

    if sealed:
        accept_mode = accept
        upper = {node: seats * 2 for node in nodes}
        strict_lower = {node: (0 if node in sealed else max(0, needs.get(node, 0)))
                        for node in nodes}
        design = _enumerate(nodes, allowed, parties, base, seats, strict_lower, upper,
                            accept_mode)
        if design is None:
            design = _enumerate(nodes, allowed, parties, base, seats,
                                {node: 0 for node in nodes}, upper, accept_mode)
    else:
        design = _enumerate(nodes, allowed, parties, base, seats, dict(needs), dict(needs))
    if design is None:
        return None, None
    combined = Counter(base)
    combined.update(design)
    active = [node for node in nodes if _degree(combined, node) > 0]
    return design, _design_report(nodes, combined, parties, active)


def _party_bound(mult, nodes, party):
    """Worst-case bound for a party, or None when it is not estimable."""
    return worst_bound(nodes, mult, party["first"], party["second"])


# ---------------------------------------------------------------------------
# Persistence and public actions.
# ---------------------------------------------------------------------------
def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS blind_review_sheets(
            sheet_id TEXT PRIMARY KEY, digest TEXT NOT NULL, tiles TEXT NOT NULL,
            needs TEXT NOT NULL, patterns TEXT NOT NULL, parties TEXT NOT NULL,
            sessions TEXT NOT NULL, original_sessions TEXT NOT NULL,
            promised TEXT NOT NULL, bounds TEXT NOT NULL, status TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS blind_review_loans(
            receipt TEXT PRIMARY KEY, sheet_id TEXT NOT NULL REFERENCES blind_review_sheets(sheet_id),
            session TEXT NOT NULL, reader TEXT, issued_at INTEGER NOT NULL,
            first TEXT NOT NULL, second TEXT NOT NULL, layout TEXT,
            first_rotation INTEGER, second_rotation INTEGER, UNIQUE(sheet_id, session)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS blind_review_scores(
            receipt TEXT PRIMARY KEY REFERENCES blind_review_loans(receipt),
            score INTEGER NOT NULL, recorded_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS blind_review_seals(
            sheet_id TEXT NOT NULL REFERENCES blind_review_sheets(sheet_id), tile TEXT NOT NULL,
            sealed_at INTEGER NOT NULL, PRIMARY KEY(sheet_id, tile)
        )
    """)


def _load(db, sheet_id):
    row = db.execute("SELECT * FROM blind_review_sheets WHERE sheet_id=?", (sheet_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "sheet_unknown", "No blind review session sheet with this identifier")
    return row


def _sheet_id(data):
    return inputs.token(_single(data, ("sheet_id", "request_id", "sheet", "id")), "sheet_id")


def _public(row):
    tiles = json.loads(row["tiles"])
    return {"sheet_id": row["sheet_id"], "status": row["status"],
            "tiles": [item["id"] for item in tiles],
            "needs": json.loads(row["needs"]),
            "sessions": json.loads(row["sessions"]),
            "original_sessions": json.loads(row["original_sessions"]),
            "promised": json.loads(row["promised"]),
            "bounds": json.loads(row["bounds"]),
            "calibration": CALIBRATION}


def open_sheet(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    sheet_id = _sheet_id(data)
    digest = payload_hash(data)
    previous = db.execute("SELECT digest FROM blind_review_sheets WHERE sheet_id=?",
                          (sheet_id,)).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise ServiceError(409, "sheet_conflict", "Sheet identifier already names different staging")
        return _public(_load(db, sheet_id))
    raw_tiles = _single(data, ("tiles", "tile_ids", "participants"))
    if not isinstance(raw_tiles, list) or not 2 <= len(raw_tiles) <= 12:
        raise ValueError("tiles must list 2-12 participating tiles")
    stock = None
    if all(isinstance(item, str) for item in raw_tiles):
        active = inputs.active(db, required=False)
        if active["feed"]:
            stock = inputs.rows(db, active["feed"])
    tiles = _resolve_tiles(raw_tiles, _single(data, ("catalog", "stock")), stock)
    needs = _needs(_single(data, ("appearances", "tile_counts", "counts", "times", "visits")), tiles)
    raw_layouts = _single(data, ("layouts", "faces", "cell_layouts", "diagrams"))
    if not isinstance(raw_layouts, list) or not 1 <= len(raw_layouts) <= 40:
        raise ValueError("layouts must list 1-40 two-cell layouts")
    patterns = [_layout(item, tiles[0]["scale"], tiles[0]["material"]) for item in raw_layouts]
    raw_parties = _single(data, ("parties", "requests", "clients", "readers"))
    if not isinstance(raw_parties, list) or not 1 <= len(raw_parties) <= 8:
        raise ValueError("parties must list 1-8 requests")
    parties = [_party(item, needs) for item in raw_parties]
    if len({party["name"] for party in parties}) != len(parties):
        raise ValueError("Party names must be distinct")
    design, report = _solve(patterns, tiles, needs, parties)
    if design is None:
        raise ServiceError(409, "staging_unavailable",
                           "No session sheet keeps every pair estimable after one absence")
    sessions = _build_sessions(design, _allowed(patterns, tiles))
    db.execute("INSERT INTO blind_review_sheets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (sheet_id, digest, encode(tiles), encode(needs), encode(patterns), encode(parties),
                encode(sessions), encode(sessions), encode(report), encode(report), "ready"))
    return _public(_load(db, sheet_id))


def read_sheet(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    row = _load(db, _sheet_id(data))
    return _public(row)


def checkout(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    sheet_id = _sheet_id(data)
    receipt = inputs.token(_single(data, ("receipt", "loan_receipt", "slip")), "receipt")
    session = inputs.token(_single(data, ("session", "seat", "slot", "session_id")), "session")
    reader = _single(data, ("reader", "operator", "tester", "person"))
    reader = None if reader is None else inputs.token(reader, "reader")
    at = inputs.timestamp(_single(data, ("at", "issued_at", "time"), 0), "issued_at")
    row = _load(db, sheet_id)
    prior = db.execute("SELECT * FROM blind_review_loans WHERE receipt=?", (receipt,)).fetchone()
    if prior:
        if (prior["sheet_id"], prior["session"], prior["reader"], prior["issued_at"]) == \
                (sheet_id, session, reader, at):
            return _loan(prior)
        raise ServiceError(409, "loan_conflict", "Receipt already names another checkout")
    if row["status"] == "paused":
        raise ServiceError(409, "staging_paused",
                           "Remaining sessions are paused; collect the issued sessions")
    sessions = json.loads(row["sessions"])
    entry = next((item for item in sessions if item["session"] == session), None)
    if entry is None:
        raise ServiceError(404, "session_unknown", "No such session on this sheet")
    if db.execute("SELECT receipt FROM blind_review_loans WHERE sheet_id=? AND session=?",
                  (sheet_id, session)).fetchone():
        raise ServiceError(409, "session_taken", "This session was already checked out")
    sealed = {item["tile"] for item in db.execute(
        "SELECT tile FROM blind_review_seals WHERE sheet_id=?", (sheet_id,))}
    if entry["first"] in sealed or entry["second"] in sealed:
        raise ServiceError(409, "tile_sealed", "A tile of this session is sealed")
    db.execute("INSERT INTO blind_review_loans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (receipt, sheet_id, session, reader, at, entry["first"], entry["second"],
                entry.get("layout"), entry.get("first_rotation"), entry.get("second_rotation")))
    return _loan(db.execute("SELECT * FROM blind_review_loans WHERE receipt=?", (receipt,)).fetchone())


def _loan(row):
    return {"receipt": row["receipt"], "sheet_id": row["sheet_id"], "session": row["session"],
            "reader": row["reader"], "issued_at": row["issued_at"],
            "first": row["first"], "second": row["second"], "layout": row["layout"],
            "first_rotation": row["first_rotation"], "second_rotation": row["second_rotation"],
            "order": [row["first"], row["second"]]}


def record_score(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    receipt = inputs.token(_single(data, ("receipt", "loan_receipt", "slip")), "receipt")
    score = inputs.number(_single(data, ("score", "difference", "delta", "value", "reading")),
                          "score", -10**6, 10**6)
    at = inputs.timestamp(_single(data, ("at", "recorded_at", "time"), 0), "recorded_at")
    loan = db.execute("SELECT * FROM blind_review_loans WHERE receipt=?", (receipt,)).fetchone()
    if loan is None:
        raise ServiceError(404, "receipt_unknown", "No blind review loan with this receipt")
    previous = db.execute("SELECT * FROM blind_review_scores WHERE receipt=?", (receipt,)).fetchone()
    if previous:
        if previous["score"] == score:
            return _score(loan, previous)
        raise ServiceError(409, "score_conflict",
                           f"A different reading of {previous['score']} is already registered")
    db.execute("INSERT INTO blind_review_scores VALUES (?, ?, ?)", (receipt, score, at))
    return _score(loan, db.execute("SELECT * FROM blind_review_scores WHERE receipt=?",
                                   (receipt,)).fetchone())


def _score(loan, score):
    return {"receipt": loan["receipt"], "sheet_id": loan["sheet_id"], "session": loan["session"],
            "first": loan["first"], "second": loan["second"], "score": score["score"],
            "recorded_at": score["recorded_at"],
            "reading": {"first": loan["first"], "second": loan["second"], "score": score["score"]}}


def _issued(db, sheet_id):
    return db.execute("SELECT * FROM blind_review_loans WHERE sheet_id=? ORDER BY session",
                      (sheet_id,)).fetchall()


def _sealed(db, sheet_id):
    return {item["tile"] for item in db.execute(
        "SELECT tile FROM blind_review_seals WHERE sheet_id=?", (sheet_id,))}


def seal_tile(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    sheet_id = _sheet_id(data)
    tile = inputs.token(_single(data, ("tile", "tile_id")), "tile")
    at = inputs.timestamp(_single(data, ("at", "sealed_at", "time"), 0), "sealed_at")
    row = _load(db, sheet_id)
    if tile not in [item["id"] for item in json.loads(row["tiles"])]:
        raise ValueError("Only a participating tile can be sealed")
    if not db.execute("SELECT 1 FROM blind_review_seals WHERE sheet_id=? AND tile=?",
                      (sheet_id, tile)).fetchone():
        db.execute("INSERT INTO blind_review_seals VALUES (?, ?, ?)", (sheet_id, tile, at))
    status = _replan(db, sheet_id)
    current = _load(db, sheet_id)
    return {"sheet_id": sheet_id, "tile": tile, "status": status,
            "sessions": json.loads(current["sessions"]),
            "promised": json.loads(current["promised"]),
            "bounds": json.loads(current["bounds"])}


def _replan(db, sheet_id):
    """Swap tiles into unclaimed sessions, or pause the remaining loan desk.

    Already-issued sessions keep their physical tiles.  Unclaimed sessions are
    re-solved from the same tile stock, keeping the original table appearances
    and the promised party bounds.  If that is impossible the remaining seats
    pause; issued sessions still count towards the closing report.
    """
    row = _load(db, sheet_id)
    if row["status"] == "paused":
        return "paused"
    tiles = _stored_tiles(json.loads(row["tiles"]))
    needs = dict(json.loads(row["needs"]))
    patterns = _stored_patterns(json.loads(row["patterns"]))
    parties = json.loads(row["parties"])
    sessions = json.loads(row["sessions"])
    loans = _issued(db, sheet_id)
    sealed = _sealed(db, sheet_id)
    issued_at = {loan["session"]: loan for loan in loans}
    base = Counter()
    for loan in loans:
        base[edge(loan["first"], loan["second"])] += 1
        needs[loan["first"]] -= 1
        needs[loan["second"]] -= 1
    if any(value < 0 for value in needs.values()):
        return _pause(db, sheet_id)
    slots = [item["session"] for item in sessions if item["session"] not in issued_at]
    if sum(needs.values()) != 2 * len(slots):
        return _pause(db, sheet_id)
    if not slots:
        nodes = [item["id"] for item in tiles]
        mixed = multiplicity(sessions)
        active = [node for node in nodes if _degree(mixed, node) > 0]
        report = _design_report(nodes, mixed, parties, active)
        db.execute("UPDATE blind_review_sheets SET bounds=? WHERE sheet_id=?",
                   (encode(report), sheet_id))
        return row["status"]
    design, report = _solve(patterns, tiles, needs, parties, base, sealed)
    if design is None:
        return _pause(db, sheet_id)
    slots = [item["session"] for item in sessions if item["session"] not in issued_at]
    fresh = _build_sessions(design, _allowed(patterns, tiles), slots)
    by_session = {item["session"]: item for item in fresh}
    combined = [by_session[item["session"]] if item["session"] in by_session else item
                for item in sessions]
    mixed = multiplicity(combined)
    active = [entry["id"] for entry in tiles if _degree(mixed, entry["id"]) > 0]
    final = _design_report([entry["id"] for entry in tiles], mixed, parties, active)
    for party in parties:
        promised = next(line for line in json.loads(row["promised"])["parties"]
                        if line["name"] == party["name"])
        current = next(line for line in final["parties"] if line["name"] == party["name"])
        if promised["bound"] is not None and (
                current["bound"] is None or
                exact(current["bound"], "bound") > exact(promised["bound"], "bound")):
            return _pause(db, sheet_id)
    db.execute("UPDATE blind_review_sheets SET sessions=?, bounds=? WHERE sheet_id=?",
               (encode(combined), encode(final), sheet_id))
    return row["status"]


def _pause(db, sheet_id):
    db.execute("UPDATE blind_review_sheets SET status='paused' WHERE sheet_id=?", (sheet_id,))
    return "paused"


def _readings(db, sheet_id):
    scores = {item["receipt"]: item for item in db.execute(
        "SELECT * FROM blind_review_scores WHERE receipt IN "
        "(SELECT receipt FROM blind_review_loans WHERE sheet_id=?)", (sheet_id,))}
    return [(loan["first"], loan["second"], scores[loan["receipt"]]["score"])
            for loan in _issued(db, sheet_id) if loan["receipt"] in scores]


def _held_mult(db, sheet_id):
    mult = Counter()
    for loan in _issued(db, sheet_id):
        mult[edge(loan["first"], loan["second"])] += 1
    return mult


def report(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    sheet_id = _sheet_id(data)
    row = _load(db, sheet_id)
    tiles = [item["id"] for item in json.loads(row["tiles"])]
    parties = json.loads(row["parties"])
    readings = _readings(db, sheet_id)
    held = _held_mult(db, sheet_id)
    promised = json.loads(row["promised"])
    contrasts = []
    for index, source in enumerate(tiles):
        for sink in tiles[index + 1:]:
            value = estimate(tiles, readings, source, sink)
            variance = resistance(tiles, held, source, sink)
            contrasts.append({"first": source, "second": sink,
                              "difference": ratio(value), "min_mse": ratio(variance),
                              "missing": variance is None})
    results = []
    for party in parties:
        value = estimate(tiles, readings, party["first"], party["second"])
        variance = resistance(tiles, held, party["first"], party["second"])
        promised_line = next(line for line in promised["parties"] if line["name"] == party["name"])
        ceiling = promised_line["bound"]
        results.append({"name": party["name"], "first": party["first"], "second": party["second"],
                        "cap": party["cap"], "difference": ratio(value),
                        "min_mse": ratio(variance), "missing": variance is None,
                        "promised_bound": ceiling,
                        "within_promised_bound": None if ceiling is None else
                        (variance is not None and variance <= exact(ceiling, "bound"))})
    loans = _issued(db, sheet_id)
    scored = {loan["receipt"] for loan in loans
              if db.execute("SELECT 1 FROM blind_review_scores WHERE receipt=?",
                            (loan["receipt"],)).fetchone()}
    return {"sheet_id": sheet_id, "status": row["status"], "calibration": CALIBRATION,
            "planned_sessions": len(json.loads(row["sessions"])), "issued_sessions": len(loans),
            "scored_sessions": len(scored),
            "unscored_receipts": [loan["receipt"] for loan in loans if loan["receipt"] not in scored],
            "parties": results, "contrasts": contrasts,
            "needs": json.loads(row["needs"]), "sessions": json.loads(row["sessions"]),
            "promised": promised, "bounds": json.loads(row["bounds"])}
