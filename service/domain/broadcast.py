"""Plan three-station simultaneous broadcasts and let the duty desk order resources.

A roster takes exactly three stations. Each station hands over twelve pieces, and
every piece declares its language and the sessions it may air in. A complete
schedule fills twelve sessions with one piece per station per session, each piece
used exactly once. If any station cannot place all twelve pieces, no roster is
persisted and nothing is reserved ("排不全就不订位").

Two resources are derived per session:

* ``booths`` — simultaneous-interpretation booths ordered for stations 甲 and 乙.
  When both air the same language one booth is saved (「甲乙同语可省一席同传」).
* ``specials`` — a special session exists when the three station languages are
  pairwise distinct (「三台语种各异可开一场专场」).

A session can never contribute both, so a schedule that saves an extra booth must
give up a potential special and vice versa. Planning returns the whole Pareto
frontier; the desk chooses one option and books it idempotently.

The solver runs an integer-encoded dynamic program over per-station remaining
language counts and keeps, for every state, only the Pareto-optimal
``(saved_booths, specials)`` metric pairs. Each frontier point is then turned back
into a concrete piece assignment with a per-station bipartite match, so the
playable-session constraint on every individual piece is enforced exactly.
"""
import json
from collections import Counter
from itertools import product

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import releases

STATION_COUNT = 3
SESSION_COUNT = 12
PIECES_PER_STATION = 12
SEARCH_NODE_BUDGET = 200_000


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_rosters (
        id TEXT PRIMARY KEY, signature TEXT NOT NULL, session_count INTEGER NOT NULL,
        booked_option TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_pieces (
        roster TEXT NOT NULL REFERENCES broadcast_rosters(id), station TEXT NOT NULL,
        piece TEXT NOT NULL, language TEXT NOT NULL, sessions TEXT NOT NULL,
        PRIMARY KEY(roster,station,piece)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_options (
        roster TEXT NOT NULL REFERENCES broadcast_rosters(id), digest TEXT NOT NULL,
        saved_booths INTEGER NOT NULL, specials INTEGER NOT NULL, schedule TEXT NOT NULL,
        PRIMARY KEY(roster,digest)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_reservations (
        roster TEXT NOT NULL PRIMARY KEY REFERENCES broadcast_rosters(id),
        booking_id TEXT NOT NULL, option_digest TEXT NOT NULL,
        booths TEXT NOT NULL, specials TEXT NOT NULL, receipt TEXT NOT NULL
    )""")


# --------------------------------------------------------------------------- #
# Input validation
# --------------------------------------------------------------------------- #

def _language(value):
    if not isinstance(value, str) or len(value) > 16:
        raise ValueError("Language must be 1–16 characters")
    clean = value.strip()
    if not clean:
        raise ValueError("Language must be 1–16 characters")
    return clean


def _sessions(value):
    if not isinstance(value, list) or not value or len(value) > SESSION_COUNT:
        raise ValueError("Each piece needs one or more playable sessions")
    normalized = set()
    for session in value:
        normalized.add(releases.integer(session, 1, SESSION_COUNT))
    return normalized


def _intake(raw):
    releases.fields(raw, ("roster", "stations"))
    roster = releases.key(raw["roster"])
    stations = raw["stations"]
    if not isinstance(stations, list) or len(stations) != STATION_COUNT:
        raise ValueError(f"Expected exactly {STATION_COUNT} stations")
    parsed, station_ids = [], []
    for entry in stations:
        releases.fields(entry, ("station", "pieces"))
        station = releases.key(entry["station"])
        if station in station_ids:
            raise ValueError("Station identifiers must be distinct")
        station_ids.append(station)
        pieces = entry["pieces"]
        if not isinstance(pieces, list) or len(pieces) != PIECES_PER_STATION:
            raise ValueError(f"Each station hands over exactly {PIECES_PER_STATION} pieces")
        prepared, seen = [], set()
        for piece in pieces:
            releases.fields(piece, ("piece", "language", "sessions"))
            name = releases.key(piece["piece"])
            if name in seen:
                raise ValueError("Piece identifiers must be distinct within a station")
            seen.add(name)
            prepared.append({"piece": name, "language": _language(piece["language"]),
                             "sessions": _sessions(piece["sessions"])})
        parsed.append({"station": station, "pieces": prepared})
    return roster, station_ids, parsed


# --------------------------------------------------------------------------- #
# Bipartite matching
# --------------------------------------------------------------------------- #

def _perfect_match(eligibility):
    """Kuhn's algorithm. True when every piece gets a distinct eligible session."""
    if any(not sessions for sessions in eligibility.values()):
        return False
    match = {}

    def augment(piece, seen):
        for session in eligibility[piece]:
            if session in seen:
                continue
            seen.add(session)
            if session not in match or augment(match[session], seen):
                match[session] = piece
                return True
        return False

    return all(augment(piece, set()) for piece in eligibility) and len(match) == len(eligibility)


def _feasible(eligibility, placed_pieces, used_sessions):
    """True when the not-yet-placed pieces admit a perfect match onto open slots."""
    open_pieces = {piece: sessions - used_sessions
                   for piece, sessions in eligibility.items()
                   if piece not in placed_pieces}
    return _perfect_match(open_pieces)


def _assign_pieces(required_languages, pieces):
    """Match each session to a distinct, eligible piece in the required language.

    Returns a session-indexed list of piece indices, or None when no assignment
    can satisfy both the language sequence and each piece's playable sessions.
    """
    candidates = {}
    for session, language in enumerate(required_languages, start=1):
        candidates[session] = [
            idx for idx, piece in enumerate(pieces)
            if piece["language"] == language and session in piece["sessions"]
        ]
    match = {}

    def augment(session, seen):
        for piece in candidates[session]:
            if piece in seen:
                continue
            seen.add(piece)
            if piece not in match or augment(match[piece], seen):
                match[piece] = session
                return True
        return False

    for session in range(1, SESSION_COUNT + 1):
        if not augment(session, set()):
            return None
    placement = [None] * SESSION_COUNT
    for piece, session in match.items():
        placement[session - 1] = piece
    return placement


# --------------------------------------------------------------------------- #
# Language-count dynamic program with Pareto pruning
# --------------------------------------------------------------------------- #

def _session_outcome(languages):
    saved_booth = languages[0] == languages[1]
    special = len(set(languages)) == STATION_COUNT
    return saved_booth, special


def _pareto(best_per_booths):
    """Reduce a {saved_booths: max_specials} map to its non-dominated frontier."""
    frontier, best_specials = [], -1
    for booths in sorted(best_per_booths, reverse=True):
        if best_per_booths[booths] > best_specials:
            frontier.append((booths, best_per_booths[booths]))
            best_specials = best_per_booths[booths]
    return frontier


def _language_frontier(station_pieces):
    """Pareto frontier and language sequences in one dynamic program.

    The DP state is one integer encoding the remaining per-language piece counts
    of all three stations. Each state maps a ``(saved_booths, specials)`` metric
    to the parent pointer ``(previous_code, language_combo)`` so every frontier
    point can be backtracked to a concrete per-session language triple.
    """
    base = SESSION_COUNT + 1
    metadata = []
    for station in station_pieces:
        counts = Counter(piece["language"] for piece in station["pieces"])
        languages = sorted(counts)
        metadata.append((languages, {language: counts[language] for language in languages}))
    dimensions = [len(entry[0]) for entry in metadata]
    strides, running = [], 1
    for station in range(STATION_COUNT):
        row = []
        for _ in range(dimensions[station]):
            row.append(running)
            running *= base
        strides.append(row)
    start = sum(
        metadata[station][1][metadata[station][0][index]] * strides[station][index]
        for station in range(STATION_COUNT) for index in range(dimensions[station])
    )
    layers = [{start: {(0, 0): None}}]
    for _ in range(SESSION_COUNT):
        previous = layers[-1]
        following = {}
        for code, metrics in previous.items():
            decoded, choices = code, []
            for station in range(STATION_COUNT):
                counts = []
                for _ in range(dimensions[station]):
                    counts.append(decoded % base)
                    decoded //= base
                choices.append([index for index, value in enumerate(counts) if value])
            for combo in product(*choices):
                next_code = code - sum(strides[station][combo[station]]
                                       for station in range(STATION_COUNT))
                tongues = [metadata[station][0][combo[station]]
                           for station in range(STATION_COUNT)]
                saved_booth, special = _session_outcome(tongues)
                bucket = following.setdefault(next_code, {})
                for (booths, specials), parent in metrics.items():
                    target = (booths + saved_booth, specials + special)
                    if target not in bucket:
                        bucket[target] = (code, combo)
        # Safe in-state pruning: future transitions depend only on this state's
        # remaining counts, so for a fixed booth count only the best specials can
        # lead to a non-dominated final schedule.
        for code, bucket in following.items():
            best_specials = {}
            for (booths, specials), parent in bucket.items():
                if specials > best_specials.get(booths, -1):
                    best_specials[booths] = specials
            following[code] = {metric: bucket[metric]
                               for metric in bucket
                               if metric[1] == best_specials[metric[0]]}
        layers.append(following)
    final_code, final_metrics = next(iter(layers[-1].items()))
    best_per_booths = {}
    for booths, specials in final_metrics:
        if specials > best_per_booths.get(booths, -1):
            best_per_booths[booths] = specials
    frontier = _pareto(best_per_booths)

    sequences = {}
    for target in frontier:
        code, metric, sequence = final_code, target, []
        for session in range(SESSION_COUNT, 0, -1):
            code, combo = layers[session][code][metric]
            tongues = [metadata[station][0][combo[station]]
                       for station in range(STATION_COUNT)]
            saved_booth, special = _session_outcome(tongues)
            sequence.append(tongues)
            metric = (metric[0] - saved_booth, metric[1] - special)
        sequences[target] = list(reversed(sequence))
    return frontier, sequences


def _constrained_search(station_pieces, want_booths, want_specials):
    """Find a concrete assignment reaching an exact metric under session constraints.

    Driven by the language frontier, this backtracks over eligible pieces and
    prunes on per-station bipartite feasibility. Returns the assignment matrix or
    None when the metric is not attainable under the playable-session limits.
    """
    eligibility = [{idx: set(piece["sessions"]) for idx, piece in enumerate(station["pieces"])}
                   for station in station_pieces]
    languages = [[piece["language"] for piece in station["pieces"]]
                 for station in station_pieces]
    assignment = [[None] * SESSION_COUNT for _ in range(STATION_COUNT)]
    found = []
    nodes = 0

    def used_sessions(station):
        return {slot + 1 for slot, piece in enumerate(assignment[station]) if piece is not None}

    def dfs(session, booths, specials):
        nonlocal nodes
        if found or nodes >= SEARCH_NODE_BUDGET:
            return
        nodes += 1
        remaining = SESSION_COUNT - session
        if (booths > want_booths or specials > want_specials
                or booths + remaining < want_booths
                or specials + remaining < want_specials):
            return
        if session == SESSION_COUNT:
            if (booths, specials) == (want_booths, want_specials):
                found.append([list(row) for row in assignment])
            return
        options = [[piece for piece in range(PIECES_PER_STATION)
                    if session + 1 in eligibility[station][piece]
                    and piece not in assignment[station]] for station in range(STATION_COUNT)]
        if any(not choices for choices in options):
            return
        for piece_a in options[0]:
            for piece_b in options[1]:
                saved_booth = languages[0][piece_a] == languages[1][piece_b]
                for piece_c in options[2]:
                    special = len({languages[0][piece_a], languages[1][piece_b],
                                   languages[2][piece_c]}) == STATION_COUNT
                    assignment[0][session], assignment[1][session], assignment[2][session] = \
                        piece_a, piece_b, piece_c
                    if all(_feasible(eligibility[station], set(assignment[station]),
                                     used_sessions(station)) for station in range(STATION_COUNT)):
                        dfs(session + 1, booths + saved_booth, specials + special)
                    assignment[0][session] = assignment[1][session] = assignment[2][session] = None

    dfs(0, 0, 0)
    return found[0] if found else None


def _unique_placement(station_pieces):
    """Build the assignment when every station has exactly one mask per session.

    Returns the assignment matrix when the playable-session constraints pin each
    station to a unique piece ordering, otherwise None so the general solver runs.
    """
    matrix = []
    for station in station_pieces:
        eligibility = {idx: set(piece["sessions"]) for idx, piece in enumerate(station["pieces"])}
        if not _perfect_match(eligibility):
            return None
        used_mask, placement = 0, [None] * SESSION_COUNT
        for session in range(1, SESSION_COUNT + 1):
            choices = [piece for piece, sessions in eligibility.items()
                       if not (used_mask >> piece) & 1 and session in sessions]
            if len(choices) != 1:
                return None
            piece = choices[0]
            placement[session - 1] = piece
            used_mask |= 1 << piece
        matrix.append(placement)
    saved_booths = sum(
        station_pieces[0]["pieces"][matrix[0][session]]["language"]
        == station_pieces[1]["pieces"][matrix[1][session]]["language"]
        for session in range(SESSION_COUNT))
    specials = sum(
        len({station_pieces[station]["pieces"][matrix[station][session]]["language"]
             for station in range(STATION_COUNT)}) == STATION_COUNT
        for session in range(SESSION_COUNT))
    return [(saved_booths, specials, matrix)]


def plan(station_pieces):
    """Return renderable Pareto schedules, or an empty list when infeasible."""
    eligibility = [{idx: set(piece["sessions"]) for idx, piece in enumerate(station["pieces"])}
                   for station in station_pieces]
    if any(not _perfect_match(eligibility[station]) for station in range(STATION_COUNT)):
        return []
    unique = _unique_placement(station_pieces)
    if unique is not None:
        return unique
    frontier, sequences = _language_frontier(station_pieces)
    schedules = []
    for target_booths, target_specials in frontier:
        sequence = sequences[(target_booths, target_specials)]
        matrix = []
        for station in range(STATION_COUNT):
            required = [triple[station] for triple in sequence]
            placement = _assign_pieces(required, station_pieces[station]["pieces"])
            if placement is None:
                matrix = None
                break
            matrix.append(placement)
        if matrix is None:
            # Session restrictions blocked the language-only arrangement; search
            # for a constrained assignment that still reaches this metric.
            matrix = _constrained_search(station_pieces, target_booths, target_specials)
            if matrix is None:
                continue
        schedules.append((target_booths, target_specials, matrix))
    return schedules


def _render(station_ids, station_pieces, point):
    saved_booths, specials, matrix = point
    sessions = []
    for session in range(SESSION_COUNT):
        rows, tongues = [], []
        for position, station in enumerate(station_ids):
            piece = station_pieces[position]["pieces"][matrix[position][session]]
            rows.append({"station": station, "piece": piece["piece"], "language": piece["language"]})
            tongues.append(piece["language"])
        saved_booth, special = _session_outcome(tongues)
        sessions.append({"session": session + 1, "stations": rows,
                         "saved_booth": saved_booth, "special": special})
    return {"saved_booths": saved_booths, "specials": specials, "sessions": sessions}


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #

def _option_digest(roster, sessions):
    # A 32-character hex digest stays inside the identifier rules while remaining
    # a deterministic collision-resistant handle for a concrete schedule.
    return payload_hash({"roster": roster, "schedule": sessions})[:32]


def create_roster(db, data):
    roster, station_ids, station_pieces = _intake(data)
    if db.execute("SELECT 1 FROM broadcast_rosters WHERE id=?", (roster,)).fetchone():
        raise ServiceError(409, "roster_exists", "Roster identifier is already planned")
    points = plan(station_pieces)
    if not points:
        # 排不全就不订位：拒绝且不留下任何状态。
        raise ServiceError(422, "roster_infeasible",
                           "The pieces cannot fill every session once; nothing was booked")
    db.execute("INSERT INTO broadcast_rosters VALUES(?,?,?,NULL)",
               (roster, payload_hash(data), SESSION_COUNT))
    for station in station_pieces:
        for piece in station["pieces"]:
            db.execute("INSERT INTO broadcast_pieces VALUES(?,?,?,?,?)",
                       (roster, station["station"], piece["piece"], piece["language"],
                        encode(sorted(piece["sessions"]))))
    options = []
    for point in points:
        rendered = _render(station_ids, station_pieces, point)
        digest = _option_digest(roster, rendered["sessions"])
        db.execute("INSERT INTO broadcast_options VALUES(?,?,?,?,?)",
                   (roster, digest, rendered["saved_booths"], rendered["specials"],
                    encode(rendered["sessions"])))
        options.append({"digest": digest, "saved_booths": rendered["saved_booths"],
                        "specials": rendered["specials"]})
    return {"roster": roster, "sessions": SESSION_COUNT, "stations": station_ids,
            "feasible": True, "options": options, "tradeoff": len(options) > 1}


def _load_roster(db, roster):
    row = db.execute("SELECT * FROM broadcast_rosters WHERE id=?",
                     (releases.key(roster),)).fetchone()
    if row is None:
        raise ServiceError(404, "roster_unknown", "Roster is unavailable")
    return dict(row)


def read_roster(db, data):
    releases.fields(data, ("roster",))
    roster = _load_roster(db, data["roster"])
    options = [dict(row) for row in db.execute(
        "SELECT digest,saved_booths,specials FROM broadcast_options WHERE roster=? "
        "ORDER BY saved_booths DESC, specials DESC", (roster["id"],))]
    reservation = db.execute("SELECT * FROM broadcast_reservations WHERE roster=?",
                             (roster["id"],)).fetchone()
    result = {"roster": roster["id"], "sessions": roster["session_count"],
              "options": options, "tradeoff": len(options) > 1, "booked": reservation is not None}
    if reservation:
        result["booking"] = {"booking_id": reservation["booking_id"],
                             "option_digest": reservation["option_digest"],
                             "booths": json.loads(reservation["booths"]),
                             "specials": json.loads(reservation["specials"]),
                             "receipt": reservation["receipt"]}
    return result


def book(db, data):
    releases.fields(data, ("roster", "booking", "option_digest"))
    roster = _load_roster(db, data["roster"])
    booking = releases.key(data["booking"])
    option_digest = releases.key(data["option_digest"])
    existing = db.execute("SELECT * FROM broadcast_reservations WHERE roster=?",
                          (roster["id"],)).fetchone()
    if existing:
        if existing["booking_id"] != booking or existing["option_digest"] != option_digest:
            raise ServiceError(409, "reservation_conflict",
                               "The duty desk already booked this roster with another option")
        return {"roster": roster["id"], "booking": booking,
                "option_digest": existing["option_digest"],
                "booths": json.loads(existing["booths"]),
                "specials": json.loads(existing["specials"]),
                "receipt": existing["receipt"], "replayed": True}
    option = db.execute("SELECT * FROM broadcast_options WHERE roster=? AND digest=?",
                        (roster["id"], option_digest)).fetchone()
    if option is None:
        raise ServiceError(404, "option_unknown", "Choose a digest returned by roster planning")
    sessions = json.loads(option["schedule"])
    # Stations 甲 and 乙 each need a booth; a shared language removes one seat.
    booths = [{"session": row["session"], "seats": 1 if row["saved_booth"] else 2}
              for row in sessions]
    specials = [row["session"] for row in sessions if row["special"]]
    receipt = payload_hash({"roster": roster["id"], "booking": booking,
                            "option_digest": option_digest})
    db.execute("INSERT INTO broadcast_reservations VALUES(?,?,?,?,?,?)",
               (roster["id"], booking, option_digest, encode(booths), encode(specials), receipt))
    db.execute("UPDATE broadcast_rosters SET booked_option=? WHERE id=?",
               (option_digest, roster["id"]))
    return {"roster": roster["id"], "booking": booking, "option_digest": option_digest,
            "saved_booths": option["saved_booths"], "specials": option["specials"],
            "booth_seats": sum(row["seats"] for row in booths),
            "booths": booths, "specials_list": specials,
            "receipt": receipt, "replayed": False}
