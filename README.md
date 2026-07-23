# Bar Trivia

Flask + SQLite app for running bar trivia: admin panel for teams/questions/live scoring,
a public scoreboard, and tournament mode that carries scores across weekly sessions.

## Setup

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python app.py
```

Visit `http://localhost:5000`. Admin login is at `/admin/login`.

`TRIVIA_ADMIN_PASSWORD` and `TRIVIA_SECRET_KEY` must be set before starting the server. Copy
`.env.example` to `.env` and fill in real values (it's gitignored, so it stays local):

```bash
cp .env.example .env
# edit .env with your own values
./venv/bin/python app.py
```

Alternatively, export them directly:

```bash
export TRIVIA_ADMIN_PASSWORD="something-better"
export TRIVIA_SECRET_KEY="a-random-string"
./venv/bin/python app.py
```

The SQLite database file (`trivia.db`) is created automatically on first run.

## How it's structured

- **Teams** are persistent (`Team`) and reused across sessions — this is what makes tournament
  mode work. Each session tracks a team's participation and score via `SessionTeam`.
- **Sessions** (`Session`) are one trivia night. A session can optionally belong to a
  **Tournament**, in which case `/tournament/<id>` sums a team's score across every session
  in that tournament.
- Each session gets 3 **Rounds** automatically. From the session's admin page, each round can be
  set to one of six **round types**: Multiple Choice, Short Answer, Jeopardy (responses must be
  phrased as a question — a soft on-screen reminder only, not enforced), Pyramid (broad-to-narrow
  clues), Photo Identification, or Song Identification. Changing a round's type at any point is
  allowed but doesn't move or convert existing questions, so set it before adding questions.
  - **MC / Short Answer / Jeopardy / Photo / Song** rounds all use the same 3-section layout, with
    a **configurable number of questions per section** (default 5, editable per round from the
    session's admin page — 1 to 20). Any question in any section can optionally be a **wager
    bonus question**: the team's score is `+wager` if correct and `-wager` if incorrect, instead
    of the question's fixed point value. There's no cap on how many bonus questions a section can
    have and no section restriction — check the "wager bonus question" box when adding or editing
    a question, or flip it live from the scoring UI (see below) without leaving the game. Bonus
    questions don't count against the per-section question limit. Photo and Song questions add a
    pasted media URL (image link, or audio/YouTube link) shown alongside the question on both the
    question-entry and scoring admin pages. Lowering the per-section count below however many
    non-bonus questions already exist in the fullest section is blocked — delete some first.
  - **Pyramid** rounds use their own structure instead: a list of clue sets, each with one answer
    and several ordered clues (broadest/hardest first, narrowest/easiest last). No sections, no
    bonus wager. Scoring is flat — 1 point for a correct guess, regardless of which clue it came
    on.
- Each regular (non-bonus) question has its own **point value** (default 1, set when the question
  is added) — worth that many points for a correct answer, 0 otherwise. Bonus questions ignore
  this and use the team's wager instead.
- **Scoring during the game** happens right on the Display Control page, next to whatever
  question or clue set is currently on screen: one compact "Correct" toggle per team (plus a
  wager box for bonus questions), saving instantly over AJAX as each one is clicked — no form to
  fill out and submit, no risk of losing a batch of unsaved checkboxes. It's part of the same
  sticky "Currently showing" card as the Next/Previous controls, so scoring and moving to the
  next item stay in one place. For bulk review or after-the-fact corrections, the full matrix of
  team × question with checkboxes and wager fields is still there at
  `/admin/session/<id>/round/<n>/score` (or the pyramid-specific version for Pyramid rounds).
- If two or more teams are tied for first at the end of a round, the admin can log a
  **tiebreaker** question between just those teams; the winner gets a 1-point tiebreak
  question recorded (visible on the public scoreboard) to resolve the tie cleanly.
- The public scoreboard (`/session/<id>`) and tournament standings (`/tournament/<id>`) are
  read-only, no login required — that's the page you'd put on a TV or let teams refresh on
  their phones.
- **"Now Showing" display** (`/session/<id>/display`) is a second, full-screen public page meant
  for a projector or TV — it shows whatever the admin currently has live (a question with its
  choices/media, or a pyramid clue set) and whether the answer is revealed. It's driven from
  **Display Control** in the session's admin page: click "Show" next to any question or clue set
  to put it up, "Show Next Clue" to advance a pyramid set, "Reveal/Hide Answer" to toggle the
  answer, and "Clear Display" to blank it (e.g. between rounds). The public page polls a small
  JSON endpoint (`/session/<id>/display.json`) on a timer rather than using WebSockets — no extra
  infrastructure needed. **The polling interval is admin-configurable** (1–120 seconds, default
  5) from the same Display Control page; the public page picks up a changed interval on its very
  next poll, no reload needed.
  - **Click-through navigation**: once something's showing, "◀ Previous" / "Next ▶" buttons step
    through the rest of that round's questions or clue sets in order, so running a round is a
    matter of clicking Next (or pressing the **← / → arrow keys**, or **R** to reveal/hide the
    answer — all live in the sticky "Currently showing" card) rather than hunting through the
    full list each time. A small "Item 3 of 15 in round" badge tracks progress, and the item
    currently live is highlighted and auto-scrolled into view in the list below.
  - **Live preview**: the "Currently showing" card includes a small (220×124) scaled-down
    `<iframe>` of the actual public display page, so the admin can see exactly what the
    projector/TV shows without looking away from the laptop — click it to open the full-size
    page in a new tab.
  - **Countdown timer**: the Display Control page has Start/Pause/Resume/Reset controls and a
    **question timer length that's admin-adjustable (default 2 minutes = 120 seconds)**. The
    server tracks the absolute end time, so the countdown stays accurate regardless of the
    polling interval; the public page ticks it down locally between polls and resyncs on each
    one. Showing a new question or clue set automatically resets the timer (stopped) so a
    leftover countdown doesn't carry over — the host clicks Start when ready.
  - **QR code**: the projector display shows a QR code (bottom-left corner) linking straight to
    the public scoreboard (`/session/<id>`), generated on the fly as SVG at `/session/<id>/qr.svg`
    (`qrcode` package, no image-processing dependency needed). Patrons can scan it to follow
    scores on their own phones instead of the host reading out a URL. **On/off per session** via
    a checkbox on Display Control — toggling it updates already-open projector displays on their
    next poll, no page reload needed.
  - **Scoreboard check**: from Display Control, "Show Scoreboard Check" swaps the projector over
    to the live standings at any point — a manual, host-triggered action, not automatic. Each
    round also has a **configurable reminder interval** (default 5 — matching the default
    questions-per-section) that counts how many questions/clue sets have been shown since the
    last check; once that count is reached, the round's card is flagged "check due" with a
    one-click "Show Scoreboard Check & Reset Counter" button. Setting the interval to 0 turns the
    reminder off for that round without affecting the always-available manual button.
- **CSV exports** — from the session's admin page, "Export Scores" downloads the final standings
  (team, per-round score, total) and "Export Questions" downloads the full question/answer set
  for that session (including pyramid clue sets), useful for record-keeping or archiving a night
  without giving someone admin access.

## Known simplifications / things to revisit

- **Scoring is admin-entered**, not submitted by teams. The data model (`ScoreEntry` keyed by
  team + question) is already shaped to support teams submitting their own answers later; that
  would need: a per-team access code, a "current question" / reveal-state pointer per round so
  teams can't see upcoming questions or answers early, and a pending/review state for
  short-answer grading (multiple choice could auto-grade; short answer generally can't).
- The scoreboard page (`/session/<id>`) is still static HTML — refresh manually, or point people
  at the polling "Now Showing" display instead if you want something that updates itself.
- The admin login is a single shared password, not per-user accounts — fine for one host
  running the show, not meant for multiple concurrent admins with different permissions.
