CREATE TABLE IF NOT EXISTS archive_rolls (
  roll TEXT PRIMARY KEY,
  campus TEXT NOT NULL,
  capacity INTEGER NOT NULL CHECK(capacity > 0),
  expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inquiry_ledger (
  inquiry TEXT PRIMARY KEY,
  campus TEXT NOT NULL,
  desk TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK(outcome IN ('answered','no_route','pending')),
  first_passage TEXT REFERENCES passageways(passage),
  roll TEXT REFERENCES archive_rolls(roll),
  registered_at INTEGER NOT NULL,
  revised_at INTEGER,
  CHECK (
    (outcome = 'answered' AND first_passage IS NOT NULL)
    OR (outcome IN ('no_route','pending') AND first_passage IS NULL)
  ),
  CHECK (outcome <> 'pending' OR roll IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS inquiry_roll_index ON inquiry_ledger(roll, outcome);
CREATE INDEX IF NOT EXISTS inquiry_desk_index ON inquiry_ledger(campus, desk, registered_at);
CREATE TABLE IF NOT EXISTS roll_pulls (
  campus TEXT NOT NULL,
  desk TEXT NOT NULL,
  shift TEXT NOT NULL,
  roll TEXT NOT NULL REFERENCES archive_rolls(roll),
  pulled_at INTEGER NOT NULL,
  verifiable INTEGER NOT NULL CHECK(verifiable >= 0),
  reason TEXT NOT NULL,
  PRIMARY KEY(campus, desk, shift)
);
