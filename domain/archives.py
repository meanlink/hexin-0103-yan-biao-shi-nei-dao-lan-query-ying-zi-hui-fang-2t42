"""Replay the original direction desk ledger and pull at most one paper roll per shift."""
from domain import passages
from runtime.errors import BusinessError

ANSWERED, NO_ROUTE, PENDING = "answered", "no_route", "pending"


def get_roll(conn, roll):
    row = conn.execute("SELECT * FROM archive_rolls WHERE roll=?", (roll,)).fetchone()
    if row is None:
        raise BusinessError("Archive roll was not registered", 404)
    return row


def get_inquiry(conn, key):
    row = conn.execute("SELECT * FROM inquiry_ledger WHERE inquiry=?", (key,)).fetchone()
    if row is None:
        raise BusinessError("Inquiry was not registered", 404)
    return row


def register_roll(conn, body, role=None):
    roll, campus = passages.field(body, "roll"), passages.field(body, "campus")
    capacity = passages.number(body, "capacity", 1)
    expires_at = passages.number(body, "expires_at", 1)
    if conn.execute("SELECT 1 FROM archive_rolls WHERE roll=?", (roll,)).fetchone():
        raise BusinessError("Archive roll is already registered")
    conn.execute("INSERT INTO archive_rolls VALUES(?,?,?,?)", (roll, campus, capacity, expires_at))
    return {"roll": roll, "campus": campus, "capacity": capacity, "expires_at": expires_at}


def register_inquiry(conn, body, role=None):
    key = passages.field(body, "inquiry")
    campus, desk = passages.field(body, "campus"), passages.field(body, "desk")
    outcome = passages.field(body, "outcome")
    if outcome not in (ANSWERED, NO_ROUTE, PENDING):
        raise BusinessError("Inquiry outcome must be answered, no_route or pending", 400)
    if conn.execute("SELECT 1 FROM inquiry_ledger WHERE inquiry=?", (key,)).fetchone():
        raise BusinessError("Inquiry is already on the ledger")
    at = passages.number(body, "at", 1)
    first = body.get("first_passage")
    if outcome == ANSWERED:
        if not isinstance(first, str):
            raise BusinessError("Answered inquiry needs the originally recommended passage", 400)
        passage = passages.get(conn, passages.field(body, "first_passage"))
        if passage["campus"] != campus:
            raise BusinessError("Recommended passage belongs to another campus", 400)
        roll = None
    else:
        passage = None
        roll = None
        if outcome == PENDING:
            if not isinstance(body.get("roll"), str):
                raise BusinessError("A pending inquiry must name the paper roll that holds its evidence", 400)
            roll = get_roll(conn, passages.field(body, "roll"))
            if roll["campus"] != campus:
                raise BusinessError("Pending inquiry must reference this campus's roll")
    conn.execute("INSERT INTO inquiry_ledger VALUES(?,?,?,?,?,?,?,?)",
                 (key, campus, desk, outcome, passage["passage"] if passage else None,
                  roll["roll"] if roll else None, at, None))
    return {"inquiry": key, "campus": campus, "desk": desk, "outcome": outcome,
            "first_passage": passage["passage"] if passage else None,
            "roll": roll["roll"] if roll else None}


def pull_roll(conn, body, role=None):
    campus, desk, shift = (passages.field(body, item) for item in ("campus", "desk", "shift"))
    at = passages.number(body, "at", 1)
    existing = conn.execute(
        "SELECT * FROM roll_pulls WHERE campus=? AND desk=? AND shift=?", (campus, desk, shift)
    ).fetchone()
    if existing:
        raise BusinessError("This shift already holds one roll; a second pull cannot take another slot", 409)
    rows = conn.execute(
        "SELECT r.roll,r.capacity,r.expires_at,COUNT(i.inquiry) AS waiting "
        "FROM archive_rolls r LEFT JOIN inquiry_ledger i "
        "ON i.roll=r.roll AND i.outcome=? "
        "WHERE r.campus=? AND r.expires_at>? "
        "GROUP BY r.roll,r.capacity,r.expires_at",
        (PENDING, campus, at),
    ).fetchall()
    candidates = [dict(row, verifiable=min(row["capacity"], row["waiting"])) for row in rows]
    if not candidates or not any(row["verifiable"] for row in candidates):
        raise BusinessError("No retained roll can clear a pending inquiry for this shift", 409)
    chosen = max(candidates, key=lambda row: (row["verifiable"], row["expires_at"], row["roll"]))
    retained = [
        {"roll": row["roll"], "verifiable": row["verifiable"], "expires_at": row["expires_at"],
         "rejected": ("fewer_pending_cases" if row["verifiable"] < chosen["verifiable"]
                      else "earlier_return_deadline")}
        for row in candidates if row["roll"] != chosen["roll"] and row["verifiable"]
    ]
    reason = (f"{chosen['verifiable']} pending case(s) clearable before the roll leaves at "
              f"{chosen['expires_at']}; more than any alternative retained roll")
    conn.execute("INSERT INTO roll_pulls VALUES(?,?,?,?,?,?,?)",
                 (campus, desk, shift, chosen["roll"], at, chosen["verifiable"], reason))
    return {"campus": campus, "desk": desk, "shift": shift, "pull": chosen["roll"],
            "capacity": chosen["capacity"], "expires_at": chosen["expires_at"],
            "verifiable": chosen["verifiable"], "reason": reason, "rejected_rolls": retained}


def get_pull(conn, campus, desk, shift):
    pull = conn.execute(
        "SELECT * FROM roll_pulls WHERE campus=? AND desk=? AND shift=?", (campus, desk, shift)
    ).fetchone()
    if pull is None:
        raise BusinessError("This shift has not pulled a roll", 404)
    return pull


def record_paper_answer(conn, body, role=None):
    key = passages.field(body, "inquiry")
    shift = passages.field(body, "shift")
    recommended = passages.get(conn, passages.field(body, "first_passage"))
    at = passages.number(body, "at", 1)
    inquiry = get_inquiry(conn, key)
    if inquiry["outcome"] != PENDING:
        raise BusinessError("Only a pending inquiry waits for a paper record", 409)
    if recommended["campus"] != inquiry["campus"]:
        raise BusinessError("Paper answer belongs to another campus", 400)
    pull = get_pull(conn, inquiry["campus"], inquiry["desk"], shift)
    if pull["roll"] != inquiry["roll"]:
        raise BusinessError("The pulled roll does not hold this inquiry's paper record", 409)
    conn.execute(
        "UPDATE inquiry_ledger SET outcome=?,first_passage=?,revised_at=? WHERE inquiry=?",
        (ANSWERED, recommended["passage"], at, key),
    )
    return {"inquiry": key, "outcome": ANSWERED, "first_passage": recommended["passage"],
            "roll": inquiry["roll"], "revised_at": at}


def _entry(row, pull):
    item = {"inquiry": row["inquiry"], "outcome": row["outcome"],
            "first_passage": row["first_passage"], "roll": row["roll"],
            "registered_at": row["registered_at"], "revised_at": row["revised_at"]}
    if row["outcome"] == PENDING and pull is not None and row["roll"] != pull["roll"]:
        item["status"] = "still_pending"
    elif row["outcome"] == PENDING:
        item["status"] = "pending_with_pulled_roll"
    elif row["outcome"] == NO_ROUTE:
        item["status"] = "no_route_on_record"
    else:
        item["status"] = "original_answer"
    return item


def lookup_inquiry(conn, body, role=None):
    key = passages.field(body, "inquiry")
    pull = None
    if body.get("shift") is not None:
        inquiry = get_inquiry(conn, key)
        pull = get_pull(conn, inquiry["campus"], inquiry["desk"], passages.field(body, "shift"))
    else:
        inquiry = get_inquiry(conn, key)
    return _entry(inquiry, pull)


def replay_desk(conn, body, role=None):
    campus, desk = passages.field(body, "campus"), passages.field(body, "desk")
    shift = body.get("shift")
    if shift is not None:
        shift = passages.field(body, "shift")
        pull = get_pull(conn, campus, desk, shift)
    else:
        pull = None
    rows = conn.execute(
        "SELECT * FROM inquiry_ledger WHERE campus=? AND desk=? ORDER BY registered_at,inquiry",
        (campus, desk),
    ).fetchall()
    entries = [_entry(row, pull) for row in rows]
    counts = {ANSWERED: 0, NO_ROUTE: 0, PENDING: 0}
    for row in rows:
        counts[row["outcome"]] += 1
    result = {"campus": campus, "desk": desk, "total": len(entries),
              "answered": counts[ANSWERED], "no_route": counts[NO_ROUTE],
              "pending": counts[PENDING], "results": entries}
    if pull is not None:
        result["shift"] = shift
        result["pull"] = {"roll": pull["roll"], "verifiable": pull["verifiable"],
                          "expires_at": get_roll(conn, pull["roll"])["expires_at"],
                          "reason": pull["reason"]}
    return result


def roll_status(conn, body, role=None):
    campus = passages.field(body, "campus")
    rolls = conn.execute(
        "SELECT r.roll,r.capacity,r.expires_at,COUNT(i.inquiry) AS waiting "
        "FROM archive_rolls r LEFT JOIN inquiry_ledger i ON i.roll=r.roll AND i.outcome=? "
        "WHERE r.campus=? GROUP BY r.roll ORDER BY r.roll",
        (PENDING, campus),
    ).fetchall()
    return {"campus": campus,
            "rolls": [{"roll": row["roll"], "capacity": row["capacity"], "expires_at": row["expires_at"],
                       "pending_now": row["waiting"],
                       "verifiable_now": min(row["capacity"], row["waiting"])} for row in rolls]}
