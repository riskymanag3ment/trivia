from datetime import date, datetime
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class Tournament(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    is_active = db.Column(db.Boolean, default=True)

    sessions = db.relationship("Session", backref="tournament", lazy=True)


class Team(db.Model):
    """A persistent team identity, reusable across sessions/tournaments."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)

    session_links = db.relationship("SessionTeam", backref="team", lazy=True)


DEFAULT_POLL_INTERVAL_SECONDS = 5
DEFAULT_TIMER_SECONDS = 120


class Session(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    date = db.Column(db.Date, default=date.today)
    tournament_id = db.Column(db.Integer, db.ForeignKey("tournament.id"), nullable=True)
    is_active = db.Column(db.Boolean, default=True)

    # "Now showing" display state, driven by the admin, polled by the public display page.
    # No ORM relationship() on these — they're a second FK path onto round/question/pyramid_clue_set,
    # which already have their own relationships; looking them up by id in view code avoids ambiguity.
    now_showing_kind = db.Column(db.String(20), nullable=True)  # "question", "pyramid", "scoreboard", or None
    now_showing_round_id = db.Column(db.Integer, db.ForeignKey("round.id"), nullable=True)
    now_showing_question_id = db.Column(db.Integer, db.ForeignKey("question.id"), nullable=True)
    now_showing_clue_set_id = db.Column(db.Integer, db.ForeignKey("pyramid_clue_set.id"), nullable=True)
    now_showing_clue_index = db.Column(db.Integer, nullable=False, default=0)
    now_showing_reveal_answer = db.Column(db.Boolean, nullable=False, default=False)
    poll_interval_seconds = db.Column(db.Integer, nullable=False, default=DEFAULT_POLL_INTERVAL_SECONDS)
    show_qr_code = db.Column(db.Boolean, nullable=False, default=True)

    # Countdown timer for the current display item. duration is admin-adjustable; ends_at is the
    # absolute end timestamp while running; paused_remaining holds the snapshot while paused.
    timer_duration_seconds = db.Column(db.Integer, nullable=False, default=DEFAULT_TIMER_SECONDS)
    timer_ends_at = db.Column(db.DateTime, nullable=True)
    timer_paused_remaining = db.Column(db.Integer, nullable=True)

    rounds = db.relationship("Round", backref="session", lazy=True, cascade="all, delete-orphan",
                              foreign_keys="Round.session_id")
    session_teams = db.relationship("SessionTeam", backref="session", lazy=True, cascade="all, delete-orphan")

    def timer_state(self):
        """Returns (remaining_seconds_or_None, running_bool) for the countdown timer."""
        if self.timer_ends_at is not None:
            remaining = (self.timer_ends_at - datetime.utcnow()).total_seconds()
            return max(0, round(remaining)), True
        if self.timer_paused_remaining is not None:
            return self.timer_paused_remaining, False
        return None, False


class SessionTeam(db.Model):
    """A team's participation record within one session."""
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("session.id"), nullable=False)
    team_id = db.Column(db.Integer, db.ForeignKey("team.id"), nullable=False)

    score_entries = db.relationship("ScoreEntry", backref="session_team", lazy=True, cascade="all, delete-orphan")
    pyramid_score_entries = db.relationship("PyramidScoreEntry", backref="session_team", lazy=True,
                                             cascade="all, delete-orphan")

    def round_score(self, round_id):
        total = 0
        for entry in self.score_entries:
            if entry.question.round_id == round_id:
                total += entry.points
        for entry in self.pyramid_score_entries:
            if entry.clue_set.round_id == round_id:
                total += entry.points
        return total

    def total_score(self):
        return sum(e.points for e in self.score_entries) + sum(e.points for e in self.pyramid_score_entries)


ROUND_TYPES = [
    ("mc", "Multiple Choice"),
    ("short", "Short Answer"),
    ("jeopardy", "Jeopardy (responses phrased as a question)"),
    ("pyramid", "Pyramid (broad-to-narrow clues)"),
    ("photo", "Photo Identification"),
    ("song", "Song Identification"),
]
ROUND_TYPE_VALUES = [v for v, _ in ROUND_TYPES]
PYRAMID_ROUND_TYPE = "pyramid"


DEFAULT_QUESTIONS_PER_SECTION = 5
DEFAULT_SCOREBOARD_CHECK_INTERVAL = 5  # 0 disables the "due" reminder


class Round(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("session.id"), nullable=False)
    number = db.Column(db.Integer, nullable=False)  # 1, 2, 3...
    round_type = db.Column(db.String(20), nullable=False, default="mc")
    questions_per_section = db.Column(db.Integer, nullable=False, default=DEFAULT_QUESTIONS_PER_SECTION)

    # Reminder (not automatic) to pause and show the scoreboard every N items shown on the display.
    scoreboard_check_interval = db.Column(db.Integer, nullable=False, default=DEFAULT_SCOREBOARD_CHECK_INTERVAL)
    items_shown_count = db.Column(db.Integer, nullable=False, default=0)

    questions = db.relationship("Question", backref="round", lazy=True, cascade="all, delete-orphan",
                                 order_by="Question.section,Question.position")
    tiebreaks = db.relationship("Tiebreak", backref="round", lazy=True, cascade="all, delete-orphan")
    clue_sets = db.relationship("PyramidClueSet", backref="round", lazy=True, cascade="all, delete-orphan",
                                 order_by="PyramidClueSet.position")

    def round_type_label(self):
        return dict(ROUND_TYPES).get(self.round_type, self.round_type)

    def scoreboard_check_due(self):
        return (self.scoreboard_check_interval > 0 and self.items_shown_count > 0
                and self.items_shown_count % self.scoreboard_check_interval == 0)


QUESTION_TYPES = ("mc", "short")


class Question(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    round_id = db.Column(db.Integer, db.ForeignKey("round.id"), nullable=False)
    section = db.Column(db.Integer, nullable=False)   # 1, 2, 3
    position = db.Column(db.Integer, nullable=False)  # display order within section
    qtype = db.Column(db.String(10), nullable=False, default="mc")
    text = db.Column(db.Text, nullable=False)
    choices = db.Column(db.Text, nullable=True)  # newline-separated choices, mc only
    correct_answer = db.Column(db.Text, nullable=False)
    # Wager-scored bonus: any question can be flagged, toggleable any time up to when it's scored.
    is_bonus = db.Column(db.Boolean, default=False)
    media_url = db.Column(db.String(500), nullable=True)  # image/audio/YouTube link for photo & song rounds
    points = db.Column(db.Integer, nullable=False, default=1)  # value if correct; ignored for bonus (uses wager)

    score_entries = db.relationship("ScoreEntry", backref="question", lazy=True, cascade="all, delete-orphan")

    def choice_list(self):
        if not self.choices:
            return []
        return [c.strip() for c in self.choices.split("\n") if c.strip()]


class ScoreEntry(db.Model):
    """Admin-recorded outcome of one team answering one question."""
    id = db.Column(db.Integer, primary_key=True)
    session_team_id = db.Column(db.Integer, db.ForeignKey("session_team.id"), nullable=False)
    question_id = db.Column(db.Integer, db.ForeignKey("question.id"), nullable=False)
    is_correct = db.Column(db.Boolean, nullable=False, default=False)
    wager = db.Column(db.Integer, nullable=False, default=0)  # only used for bonus questions
    points = db.Column(db.Integer, nullable=False, default=0)  # computed & stored at save time

    __table_args__ = (db.UniqueConstraint("session_team_id", "question_id", name="uq_score_once"),)


class Tiebreak(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    round_id = db.Column(db.Integer, db.ForeignKey("round.id"), nullable=False)
    question_text = db.Column(db.Text, nullable=False)
    correct_answer = db.Column(db.Text, nullable=False)
    winner_session_team_id = db.Column(db.Integer, db.ForeignKey("session_team.id"), nullable=True)

    winner = db.relationship("SessionTeam", foreign_keys=[winner_session_team_id])


class PyramidClueSet(db.Model):
    """One pyramid item: a single answer with a series of clues from broad to narrow."""
    id = db.Column(db.Integer, primary_key=True)
    round_id = db.Column(db.Integer, db.ForeignKey("round.id"), nullable=False)
    position = db.Column(db.Integer, nullable=False)  # order within the round
    answer = db.Column(db.Text, nullable=False)

    clues = db.relationship("PyramidClue", backref="clue_set", lazy=True, cascade="all, delete-orphan",
                             order_by="PyramidClue.order")
    score_entries = db.relationship("PyramidScoreEntry", backref="clue_set", lazy=True,
                                     cascade="all, delete-orphan")


class PyramidClue(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    clue_set_id = db.Column(db.Integer, db.ForeignKey("pyramid_clue_set.id"), nullable=False)
    order = db.Column(db.Integer, nullable=False)  # 1 = broadest, higher = narrower
    text = db.Column(db.Text, nullable=False)


class PyramidScoreEntry(db.Model):
    """Flat 1-point-per-correct-guess scoring for a pyramid clue set."""
    id = db.Column(db.Integer, primary_key=True)
    session_team_id = db.Column(db.Integer, db.ForeignKey("session_team.id"), nullable=False)
    clue_set_id = db.Column(db.Integer, db.ForeignKey("pyramid_clue_set.id"), nullable=False)
    is_correct = db.Column(db.Boolean, nullable=False, default=False)
    points = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (db.UniqueConstraint("session_team_id", "clue_set_id", name="uq_pyramid_score_once"),)
