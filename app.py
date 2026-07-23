import csv
import io
import logging
import os
from datetime import date, datetime, timedelta
from functools import wraps
from logging.handlers import RotatingFileHandler

import qrcode
import qrcode.image.svg
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, Response

from models import (
    db, Tournament, Team, Session, SessionTeam, Round, Question, ScoreEntry, Tiebreak,
    ROUND_TYPES, ROUND_TYPE_VALUES, PYRAMID_ROUND_TYPE, PyramidClueSet, PyramidClue, PyramidScoreEntry,
    DEFAULT_QUESTIONS_PER_SECTION, DEFAULT_POLL_INTERVAL_SECONDS, DEFAULT_TIMER_SECONDS,
    DEFAULT_SCOREBOARD_CHECK_INTERVAL
)

load_dotenv()

ADMIN_PASSWORD = os.environ["TRIVIA_ADMIN_PASSWORD"]
LOG_FILE = os.path.join(os.path.dirname(__file__), "trivia.log")

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(os.path.dirname(__file__), "trivia.db")
app.config["SECRET_KEY"] = os.environ["TRIVIA_SECRET_KEY"]
db.init_app(app)

ROUNDS_PER_SESSION = 3
SECTIONS_PER_ROUND = 3


# ---------- logging ----------

def configure_logging():
    logger = logging.getLogger("trivia")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


log = configure_logging()


def log_event(action, **fields):
    """Structured one-line audit log for admin/game actions, e.g. log_event("score_saved",
    session_id=1, team="Foo", correct=True)."""
    details = " ".join(f"{k}={v}" for k, v in fields.items())
    log.info("%s %s", action, details)


# ---------- helpers ----------

def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def get_or_create_round(sess, number):
    r = Round.query.filter_by(session_id=sess.id, number=number).first()
    if not r:
        r = Round(session_id=sess.id, number=number)
        db.session.add(r)
        db.session.commit()
    return r


def compute_points(question, is_correct, wager):
    if question.is_bonus:
        wager = max(0, wager or 0)
        return wager if is_correct else -wager
    return question.points if is_correct else 0


def qtype_for_round(round_type):
    return "mc" if round_type == "mc" else "short"


def round_leaderboard(sess, round_obj):
    rows = []
    for st in sess.session_teams:
        rows.append({"session_team": st, "score": st.round_score(round_obj.id)})
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows


def tied_leaders(rows):
    if not rows:
        return []
    top_score = rows[0]["score"]
    return [r["session_team"] for r in rows if r["score"] == top_score]


def reset_timer(sess):
    sess.timer_ends_at = None
    sess.timer_paused_remaining = None


def session_standings(sess):
    rounds = Round.query.filter_by(session_id=sess.id).order_by(Round.number).all()
    standings = []
    for st in sess.session_teams:
        standings.append({
            "team": st.team.name,
            "per_round": {r.number: st.round_score(r.id) for r in rounds},
            "total": st.total_score(),
        })
    standings.sort(key=lambda s: s["total"], reverse=True)
    return rounds, standings


def build_now_showing_payload(sess):
    """The JSON the public display page polls. Reflects whatever the admin has set as 'now showing'."""
    remaining, running = sess.timer_state()
    payload = {
        "empty": True,
        "poll_interval_seconds": sess.poll_interval_seconds,
        "show_qr_code": sess.show_qr_code,
        "timer": {
            "duration_seconds": sess.timer_duration_seconds,
            "remaining_seconds": remaining,
            "running": running,
        },
    }

    if sess.now_showing_kind == "question" and sess.now_showing_question_id:
        q = Question.query.get(sess.now_showing_question_id)
        if q:
            round_obj = q.round
            payload.update({
                "empty": False,
                "kind": "question",
                "round_number": round_obj.number,
                "round_type_label": round_obj.round_type_label(),
                "text": q.text,
                "choices": q.choice_list() if q.qtype == "mc" else [],
                "media_url": q.media_url,
                "is_bonus": q.is_bonus,
                "points": q.points,
                "reveal_answer": sess.now_showing_reveal_answer,
                "answer": q.correct_answer if sess.now_showing_reveal_answer else None,
            })
    elif sess.now_showing_kind == "pyramid" and sess.now_showing_clue_set_id:
        cs = PyramidClueSet.query.get(sess.now_showing_clue_set_id)
        if cs:
            round_obj = cs.round
            clues_sorted = sorted(cs.clues, key=lambda c: c.order)
            clue_index = max(1, min(sess.now_showing_clue_index or 1, len(clues_sorted)))
            payload.update({
                "empty": False,
                "kind": "pyramid",
                "round_number": round_obj.number,
                "round_type_label": round_obj.round_type_label(),
                "clues": [c.text for c in clues_sorted[:clue_index]],
                "clue_index": clue_index,
                "total_clues": len(clues_sorted),
                "reveal_answer": sess.now_showing_reveal_answer,
                "answer": cs.answer if sess.now_showing_reveal_answer else None,
            })
    elif sess.now_showing_kind == "scoreboard":
        rounds, standings = session_standings(sess)
        payload.update({
            "empty": False,
            "kind": "scoreboard",
            "round_numbers": [r.number for r in rounds],
            "standings": standings,
        })

    return payload


# ---------- public views ----------

@app.route("/")
def index():
    sessions = Session.query.order_by(Session.date.desc()).all()
    tournaments = Tournament.query.order_by(Tournament.name).all()
    return render_template("index.html", sessions=sessions, tournaments=tournaments)


@app.route("/session/<int:session_id>")
def view_session(session_id):
    sess = Session.query.get_or_404(session_id)
    rounds = Round.query.filter_by(session_id=sess.id).order_by(Round.number).all()

    standings = []
    for st in sess.session_teams:
        per_round = {r.number: st.round_score(r.id) for r in rounds}
        standings.append({
            "team": st.team,
            "per_round": per_round,
            "total": st.total_score(),
        })
    standings.sort(key=lambda s: s["total"], reverse=True)

    tiebreaks = Tiebreak.query.join(Round).filter(Round.session_id == sess.id).all()

    return render_template("session_view.html", trivia_session=sess, rounds=rounds,
                            standings=standings, tiebreaks=tiebreaks)


@app.route("/session/<int:session_id>/display")
def public_display(session_id):
    sess = Session.query.get_or_404(session_id)
    return render_template("display.html", trivia_session=sess)


@app.route("/session/<int:session_id>/display.json")
def public_display_json(session_id):
    sess = Session.query.get_or_404(session_id)
    return jsonify(build_now_showing_payload(sess))


@app.route("/session/<int:session_id>/qr.svg")
def public_display_qr(session_id):
    Session.query.get_or_404(session_id)
    target_url = url_for("view_session", session_id=session_id, _external=True)
    factory = qrcode.image.svg.SvgPathImage
    img = qrcode.make(target_url, image_factory=factory, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml")


@app.route("/tournament/<int:tournament_id>")
def view_tournament(tournament_id):
    tourney = Tournament.query.get_or_404(tournament_id)
    sessions = Session.query.filter_by(tournament_id=tourney.id).order_by(Session.date).all()

    totals = {}  # team_id -> {"team": team, "total": int, "sessions": {session_id: score}}
    for sess in sessions:
        for st in sess.session_teams:
            entry = totals.setdefault(st.team_id, {"team": st.team, "total": 0, "sessions": {}})
            score = st.total_score()
            entry["total"] += score
            entry["sessions"][sess.id] = score

    standings = sorted(totals.values(), key=lambda e: e["total"], reverse=True)
    return render_template("tournament_view.html", tournament=tourney, sessions=sessions, standings=standings)


# ---------- admin auth ----------

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if request.form.get("password") == ADMIN_PASSWORD:
            session["is_admin"] = True
            log_event("admin_login", ip=request.remote_addr)
            return redirect(request.args.get("next") or url_for("admin_dashboard"))
        log_event("admin_login_failed", ip=request.remote_addr)
        flash("Incorrect password.")
    return render_template("admin/login.html")


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    log_event("admin_logout", ip=request.remote_addr)
    return redirect(url_for("index"))


# ---------- admin dashboard ----------

@app.route("/admin")
@admin_required
def admin_dashboard():
    sessions = Session.query.order_by(Session.date.desc()).all()
    tournaments = Tournament.query.order_by(Tournament.name).all()
    return render_template("admin/dashboard.html", sessions=sessions, tournaments=tournaments)


@app.route("/admin/tournament/new", methods=["POST"])
@admin_required
def new_tournament():
    name = request.form.get("name", "").strip()
    if name:
        db.session.add(Tournament(name=name))
        db.session.commit()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/session/new", methods=["POST"])
@admin_required
def new_session():
    name = request.form.get("name", "").strip() or f"Trivia Night {date.today()}"
    tournament_id = request.form.get("tournament_id") or None
    date_str = request.form.get("date")
    sess_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else date.today()

    sess = Session(name=name, date=sess_date, tournament_id=tournament_id)
    db.session.add(sess)
    db.session.commit()

    for n in range(1, ROUNDS_PER_SESSION + 1):
        db.session.add(Round(session_id=sess.id, number=n))
    db.session.commit()

    return redirect(url_for("admin_session", session_id=sess.id))


@app.route("/admin/session/<int:session_id>")
@admin_required
def admin_session(session_id):
    sess = Session.query.get_or_404(session_id)
    rounds = Round.query.filter_by(session_id=sess.id).order_by(Round.number).all()
    return render_template("admin/session.html", trivia_session=sess, rounds=rounds,
                            round_types=ROUND_TYPES)


@app.route("/admin/session/<int:session_id>/round/<int:round_number>/type", methods=["POST"])
@admin_required
def set_round_type(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)
    new_type = request.form.get("round_type")
    if new_type in ROUND_TYPE_VALUES:
        round_obj.round_type = new_type
        db.session.commit()
        flash(f"Round {round_number} set to {round_obj.round_type_label()}.")
    return redirect(url_for("admin_session", session_id=session_id))


@app.route("/admin/session/<int:session_id>/round/<int:round_number>/questions_per_section", methods=["POST"])
@admin_required
def set_questions_per_section(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)
    try:
        count = int(request.form.get("questions_per_section", DEFAULT_QUESTIONS_PER_SECTION))
    except ValueError:
        count = DEFAULT_QUESTIONS_PER_SECTION
    count = max(1, min(count, 20))

    section_counts = dict(
        db.session.query(Question.section, db.func.count(Question.id))
        .filter(Question.round_id == round_obj.id, Question.is_bonus.is_(False))
        .group_by(Question.section).all()
    )
    existing_max = max(section_counts.values(), default=0)
    if count < existing_max:
        flash(f"Round {round_number} already has {existing_max} questions in its fullest section — "
              f"delete some before lowering the limit below that.")
        return redirect(url_for("admin_session", session_id=session_id))

    round_obj.questions_per_section = count
    db.session.commit()
    flash(f"Round {round_number} set to {count} questions per section.")
    return redirect(url_for("admin_session", session_id=session_id))


# ---------- admin: now-showing display control ----------

def round_items(round_obj):
    """The orderd (kind, id) sequence of display items in a round, questions or pyramid clue sets."""
    if round_obj.round_type == PYRAMID_ROUND_TYPE:
        return [("pyramid", cs.id) for cs in sorted(round_obj.clue_sets, key=lambda c: c.position)]
    return [("question", q.id) for q in sorted(round_obj.questions, key=lambda q: (q.section, q.position))]


def current_item_position(sess):
    """1-based (index, total) of whatever's now showing within its round, or None if not applicable."""
    if sess.now_showing_kind not in ("question", "pyramid") or not sess.now_showing_round_id:
        return None
    round_obj = Round.query.get(sess.now_showing_round_id)
    if not round_obj:
        return None
    items = round_items(round_obj)
    current = (sess.now_showing_kind, sess.now_showing_question_id if sess.now_showing_kind == "question"
               else sess.now_showing_clue_set_id)
    if current not in items:
        return None
    return items.index(current) + 1, len(items)


def _show_question(sess, q):
    sess.now_showing_kind = "question"
    sess.now_showing_question_id = q.id
    sess.now_showing_clue_set_id = None
    sess.now_showing_clue_index = 0
    sess.now_showing_round_id = q.round_id
    sess.now_showing_reveal_answer = False
    reset_timer(sess)
    q.round.items_shown_count += 1
    db.session.commit()
    log_event("display_show_question", session_id=sess.id, round=q.round.number, question_id=q.id)


def _show_clue_set(sess, cs):
    sess.now_showing_kind = "pyramid"
    sess.now_showing_clue_set_id = cs.id
    sess.now_showing_question_id = None
    sess.now_showing_clue_index = 1
    sess.now_showing_round_id = cs.round_id
    sess.now_showing_reveal_answer = False
    reset_timer(sess)
    cs.round.items_shown_count += 1
    db.session.commit()
    log_event("display_show_clue_set", session_id=sess.id, round=cs.round.number, clue_set_id=cs.id)


def current_scoring_item(sess):
    """The live question/clue-set plus each team's existing score entry for it, for the
    quick-score panel on the display-control page. Returns (kind, item, entries_by_team_id)."""
    if sess.now_showing_kind == "question" and sess.now_showing_question_id:
        q = Question.query.get(sess.now_showing_question_id)
        if q:
            entries = {e.session_team_id: e for e in ScoreEntry.query.filter_by(question_id=q.id)}
            return "question", q, entries
    elif sess.now_showing_kind == "pyramid" and sess.now_showing_clue_set_id:
        cs = PyramidClueSet.query.get(sess.now_showing_clue_set_id)
        if cs:
            entries = {e.session_team_id: e for e in PyramidScoreEntry.query.filter_by(clue_set_id=cs.id)}
            return "pyramid", cs, entries
    return None, None, {}


@app.route("/admin/session/<int:session_id>/display")
@admin_required
def admin_display(session_id):
    sess = Session.query.get_or_404(session_id)
    rounds = Round.query.filter_by(session_id=sess.id).order_by(Round.number).all()
    questions_by_round = {
        r.id: Question.query.filter_by(round_id=r.id).order_by(Question.section, Question.position).all()
        for r in rounds
    }
    clue_sets_by_round = {
        r.id: PyramidClueSet.query.filter_by(round_id=r.id).order_by(PyramidClueSet.position).all()
        for r in rounds
    }
    score_kind, score_item, score_entries = current_scoring_item(sess)
    return render_template("admin/display.html", trivia_session=sess, rounds=rounds,
                            questions_by_round=questions_by_round, clue_sets_by_round=clue_sets_by_round,
                            now_showing=build_now_showing_payload(sess),
                            current_position=current_item_position(sess),
                            score_kind=score_kind, score_item=score_item, score_entries=score_entries)


@app.route("/admin/session/<int:session_id>/display/show_question/<int:question_id>", methods=["POST"])
@admin_required
def display_show_question(session_id, question_id):
    sess = Session.query.get_or_404(session_id)
    q = Question.query.get_or_404(question_id)
    _show_question(sess, q)
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/show_clue_set/<int:clue_set_id>", methods=["POST"])
@admin_required
def display_show_clue_set(session_id, clue_set_id):
    sess = Session.query.get_or_404(session_id)
    cs = PyramidClueSet.query.get_or_404(clue_set_id)
    _show_clue_set(sess, cs)
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/advance/<string:direction>", methods=["POST"])
@admin_required
def display_advance(session_id, direction):
    """Step to the next/previous item within whatever round is currently showing."""
    sess = Session.query.get_or_404(session_id)
    step = 1 if direction == "next" else -1
    if sess.now_showing_round_id:
        round_obj = Round.query.get(sess.now_showing_round_id)
        items = round_items(round_obj) if round_obj else []
        if items:
            pos = current_item_position(sess)
            new_idx = pos[0] - 1 + step if pos else (0 if step > 0 else len(items) - 1)
            new_idx = max(0, min(new_idx, len(items) - 1))
            kind, item_id = items[new_idx]
            if kind == "question":
                _show_question(sess, Question.query.get_or_404(item_id))
            else:
                _show_clue_set(sess, PyramidClueSet.query.get_or_404(item_id))
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/show_scoreboard", methods=["POST"])
@admin_required
def display_show_scoreboard(session_id):
    sess = Session.query.get_or_404(session_id)
    sess.now_showing_kind = "scoreboard"
    sess.now_showing_question_id = None
    sess.now_showing_clue_set_id = None
    sess.now_showing_clue_index = 0
    sess.now_showing_reveal_answer = False
    reset_timer(sess)
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/round/<int:round_number>/display/show_scoreboard", methods=["POST"])
@admin_required
def display_show_scoreboard_and_reset(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)
    round_obj.items_shown_count = 0
    sess.now_showing_kind = "scoreboard"
    sess.now_showing_question_id = None
    sess.now_showing_clue_set_id = None
    sess.now_showing_clue_index = 0
    sess.now_showing_reveal_answer = False
    reset_timer(sess)
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/round/<int:round_number>/scoreboard_check_interval", methods=["POST"])
@admin_required
def set_scoreboard_check_interval(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)
    try:
        interval = int(request.form.get("scoreboard_check_interval", DEFAULT_SCOREBOARD_CHECK_INTERVAL))
    except ValueError:
        interval = DEFAULT_SCOREBOARD_CHECK_INTERVAL
    round_obj.scoreboard_check_interval = max(0, min(interval, 50))
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/qr_code", methods=["POST"])
@admin_required
def display_set_qr_code(session_id):
    sess = Session.query.get_or_404(session_id)
    sess.show_qr_code = bool(request.form.get("show_qr_code"))
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/next_clue", methods=["POST"])
@admin_required
def display_next_clue(session_id):
    sess = Session.query.get_or_404(session_id)
    if sess.now_showing_clue_set_id:
        cs = PyramidClueSet.query.get(sess.now_showing_clue_set_id)
        if cs:
            sess.now_showing_clue_index = min(len(cs.clues), (sess.now_showing_clue_index or 0) + 1)
            db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/reveal", methods=["POST"])
@admin_required
def display_reveal(session_id):
    sess = Session.query.get_or_404(session_id)
    sess.now_showing_reveal_answer = True
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/hide", methods=["POST"])
@admin_required
def display_hide(session_id):
    sess = Session.query.get_or_404(session_id)
    sess.now_showing_reveal_answer = False
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/clear", methods=["POST"])
@admin_required
def display_clear(session_id):
    sess = Session.query.get_or_404(session_id)
    sess.now_showing_kind = None
    sess.now_showing_question_id = None
    sess.now_showing_clue_set_id = None
    sess.now_showing_clue_index = 0
    sess.now_showing_round_id = None
    sess.now_showing_reveal_answer = False
    reset_timer(sess)
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/poll_interval", methods=["POST"])
@admin_required
def display_set_poll_interval(session_id):
    sess = Session.query.get_or_404(session_id)
    try:
        seconds = int(request.form.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS))
    except ValueError:
        seconds = DEFAULT_POLL_INTERVAL_SECONDS
    seconds = max(1, min(seconds, 120))
    sess.poll_interval_seconds = seconds
    db.session.commit()
    flash(f"Display now polls every {seconds} second(s).")
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/timer/duration", methods=["POST"])
@admin_required
def display_timer_duration(session_id):
    sess = Session.query.get_or_404(session_id)
    try:
        seconds = int(request.form.get("timer_duration_seconds", DEFAULT_TIMER_SECONDS))
    except ValueError:
        seconds = DEFAULT_TIMER_SECONDS
    sess.timer_duration_seconds = max(5, min(seconds, 3600))
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/timer/start", methods=["POST"])
@admin_required
def display_timer_start(session_id):
    sess = Session.query.get_or_404(session_id)
    sess.timer_ends_at = datetime.utcnow() + timedelta(seconds=sess.timer_duration_seconds)
    sess.timer_paused_remaining = None
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/timer/pause", methods=["POST"])
@admin_required
def display_timer_pause(session_id):
    sess = Session.query.get_or_404(session_id)
    remaining, running = sess.timer_state()
    if running:
        sess.timer_paused_remaining = remaining
        sess.timer_ends_at = None
        db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/timer/resume", methods=["POST"])
@admin_required
def display_timer_resume(session_id):
    sess = Session.query.get_or_404(session_id)
    if sess.timer_paused_remaining is not None:
        sess.timer_ends_at = datetime.utcnow() + timedelta(seconds=sess.timer_paused_remaining)
        sess.timer_paused_remaining = None
        db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


@app.route("/admin/session/<int:session_id>/display/timer/reset", methods=["POST"])
@admin_required
def display_timer_reset(session_id):
    sess = Session.query.get_or_404(session_id)
    reset_timer(sess)
    db.session.commit()
    return redirect(url_for("admin_display", session_id=session_id))


# ---------- admin: teams ----------

@app.route("/admin/session/<int:session_id>/teams", methods=["GET", "POST"])
@admin_required
def admin_teams(session_id):
    sess = Session.query.get_or_404(session_id)

    if request.method == "POST":
        raw_name = request.form.get("team_name", "").strip()
        if raw_name:
            team = Team.query.filter_by(name=raw_name).first()
            if not team:
                team = Team(name=raw_name)
                db.session.add(team)
                db.session.commit()
            already_in = SessionTeam.query.filter_by(session_id=sess.id, team_id=team.id).first()
            if not already_in:
                db.session.add(SessionTeam(session_id=sess.id, team_id=team.id))
                db.session.commit()
            else:
                flash(f'"{raw_name}" is already in this session.')
        return redirect(url_for("admin_teams", session_id=sess.id))

    existing_teams = Team.query.order_by(Team.name).all()
    return render_template("admin/teams.html", trivia_session=sess, existing_teams=existing_teams)


@app.route("/admin/session/<int:session_id>/teams/<int:session_team_id>/remove", methods=["POST"])
@admin_required
def remove_team(session_id, session_team_id):
    st = SessionTeam.query.get_or_404(session_team_id)
    if st.session_id == session_id:
        db.session.delete(st)
        db.session.commit()
    return redirect(url_for("admin_teams", session_id=session_id))


# ---------- admin: questions ----------

@app.route("/admin/session/<int:session_id>/round/<int:round_number>/questions", methods=["GET", "POST"])
@admin_required
def admin_questions(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)

    if round_obj.round_type == PYRAMID_ROUND_TYPE:
        return redirect(url_for("admin_pyramid", session_id=session_id, round_number=round_number))

    qtype = qtype_for_round(round_obj.round_type)

    if request.method == "POST":
        section = int(request.form.get("section"))
        is_bonus = bool(request.form.get("is_bonus"))
        text = request.form.get("text", "").strip()
        correct_answer = request.form.get("correct_answer", "").strip()
        choices = request.form.get("choices", "").strip()
        media_url = request.form.get("media_url", "").strip()
        try:
            points = int(request.form.get("points", 1))
        except ValueError:
            points = 1

        if not text or not correct_answer:
            flash("Question text and correct answer are required.")
            return redirect(url_for("admin_questions", session_id=session_id, round_number=round_number))

        if not is_bonus:
            count = Question.query.filter_by(round_id=round_obj.id, section=section, is_bonus=False).count()
            if count >= round_obj.questions_per_section:
                flash(f"Section {section} already has {round_obj.questions_per_section} questions.")
                return redirect(url_for("admin_questions", session_id=session_id, round_number=round_number))
        position = Question.query.filter_by(round_id=round_obj.id, section=section).count() + 1

        q = Question(round_id=round_obj.id, section=section, position=position, qtype=qtype,
                     text=text, choices=choices if qtype == "mc" else None,
                     correct_answer=correct_answer, is_bonus=is_bonus,
                     media_url=media_url if round_obj.round_type in ("photo", "song") else None,
                     points=max(1, points) if not is_bonus else 1)
        db.session.add(q)
        db.session.commit()
        return redirect(url_for("admin_questions", session_id=session_id, round_number=round_number))

    questions = Question.query.filter_by(round_id=round_obj.id).order_by(Question.section, Question.position).all()
    by_section = {s: [q for q in questions if q.section == s] for s in range(1, SECTIONS_PER_ROUND + 1)}
    return render_template("admin/questions.html", trivia_session=sess, round=round_obj, by_section=by_section,
                            questions_per_section=round_obj.questions_per_section, qtype=qtype)


@app.route("/admin/question/<int:question_id>/delete", methods=["POST"])
@admin_required
def delete_question(question_id):
    q = Question.query.get_or_404(question_id)
    round_obj = q.round
    sess_id = round_obj.session_id
    round_number = round_obj.number
    db.session.delete(q)
    db.session.commit()
    return redirect(url_for("admin_questions", session_id=sess_id, round_number=round_number))


@app.route("/admin/question/<int:question_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_question(question_id):
    q = Question.query.get_or_404(question_id)
    round_obj = q.round
    sess = Session.query.get_or_404(round_obj.session_id)

    if request.method == "POST":
        text = request.form.get("text", "").strip()
        correct_answer = request.form.get("correct_answer", "").strip()
        choices = request.form.get("choices", "").strip()
        media_url = request.form.get("media_url", "").strip()
        is_bonus = bool(request.form.get("is_bonus"))
        try:
            points = int(request.form.get("points", q.points))
        except ValueError:
            points = q.points

        if not text or not correct_answer:
            flash("Question text and correct answer are required.")
            return redirect(url_for("edit_question", question_id=question_id))

        q.text = text
        q.correct_answer = correct_answer
        if q.qtype == "mc":
            q.choices = choices
        if round_obj.round_type in ("photo", "song"):
            q.media_url = media_url
        q.is_bonus = is_bonus
        if not q.is_bonus:
            q.points = max(1, points)
        db.session.commit()
        return redirect(url_for("admin_questions", session_id=round_obj.session_id, round_number=round_obj.number))

    return render_template("admin/edit_question.html", trivia_session=sess, round=round_obj, q=q)


@app.route("/admin/question/<int:question_id>/toggle_bonus", methods=["POST"])
@admin_required
def toggle_bonus(question_id):
    """Flip a question's bonus/wager flag on the fly, e.g. from the live scoring page."""
    q = Question.query.get_or_404(question_id)
    q.is_bonus = not q.is_bonus
    if not q.is_bonus and q.points < 1:
        q.points = 1
    db.session.commit()
    log_event("toggle_bonus", question_id=q.id, is_bonus=q.is_bonus)
    return redirect(url_for("admin_score", session_id=q.round.session_id, round_number=q.round.number))


# ---------- admin: pyramid clue sets ----------

@app.route("/admin/session/<int:session_id>/round/<int:round_number>/pyramid", methods=["GET", "POST"])
@admin_required
def admin_pyramid(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)

    if round_obj.round_type != PYRAMID_ROUND_TYPE:
        return redirect(url_for("admin_questions", session_id=session_id, round_number=round_number))

    if request.method == "POST":
        answer = request.form.get("answer", "").strip()
        clue_lines = [c.strip() for c in request.form.get("clues", "").splitlines() if c.strip()]

        if not answer or not clue_lines:
            flash("A pyramid clue set needs an answer and at least one clue.")
            return redirect(url_for("admin_pyramid", session_id=session_id, round_number=round_number))

        position = PyramidClueSet.query.filter_by(round_id=round_obj.id).count() + 1
        clue_set = PyramidClueSet(round_id=round_obj.id, position=position, answer=answer)
        db.session.add(clue_set)
        db.session.commit()

        for i, clue_text in enumerate(clue_lines, start=1):
            db.session.add(PyramidClue(clue_set_id=clue_set.id, order=i, text=clue_text))
        db.session.commit()

        return redirect(url_for("admin_pyramid", session_id=session_id, round_number=round_number))

    clue_sets = PyramidClueSet.query.filter_by(round_id=round_obj.id).order_by(PyramidClueSet.position).all()
    return render_template("admin/pyramid.html", trivia_session=sess, round=round_obj, clue_sets=clue_sets)


@app.route("/admin/pyramid/<int:clue_set_id>/delete", methods=["POST"])
@admin_required
def delete_clue_set(clue_set_id):
    clue_set = PyramidClueSet.query.get_or_404(clue_set_id)
    round_obj = clue_set.round
    sess_id = round_obj.session_id
    round_number = round_obj.number
    db.session.delete(clue_set)
    db.session.commit()
    return redirect(url_for("admin_pyramid", session_id=sess_id, round_number=round_number))


# ---------- admin: live scoring ----------

@app.route("/admin/score/question/<int:question_id>/team/<int:session_team_id>", methods=["POST"])
@admin_required
def score_question_entry(question_id, session_team_id):
    """AJAX endpoint backing the quick-score panel on the display-control page: saves one
    team's outcome on one question instantly, no full-round form submit needed."""
    q = Question.query.get_or_404(question_id)
    st = SessionTeam.query.get_or_404(session_team_id)
    is_correct = request.form.get("is_correct") == "1"
    wager = 0
    if q.is_bonus:
        try:
            wager = max(0, int(request.form.get("wager", 0) or 0))
        except ValueError:
            wager = 0
    points = compute_points(q, is_correct, wager)

    entry = ScoreEntry.query.filter_by(session_team_id=st.id, question_id=q.id).first()
    if not entry:
        entry = ScoreEntry(session_team_id=st.id, question_id=q.id)
        db.session.add(entry)
    entry.is_correct = is_correct
    entry.wager = wager
    entry.points = points
    db.session.commit()
    log_event("score_saved", question_id=q.id, team=st.team.name, correct=is_correct,
              wager=wager, points=points)

    return jsonify({"is_correct": is_correct, "wager": wager, "points": points,
                     "round_score": st.round_score(q.round_id), "total_score": st.total_score()})


@app.route("/admin/score/pyramid/<int:clue_set_id>/team/<int:session_team_id>", methods=["POST"])
@admin_required
def score_pyramid_entry(clue_set_id, session_team_id):
    """AJAX counterpart of score_question_entry for pyramid clue sets (flat 1 point, no wager)."""
    cs = PyramidClueSet.query.get_or_404(clue_set_id)
    st = SessionTeam.query.get_or_404(session_team_id)
    is_correct = request.form.get("is_correct") == "1"
    points = 1 if is_correct else 0

    entry = PyramidScoreEntry.query.filter_by(session_team_id=st.id, clue_set_id=cs.id).first()
    if not entry:
        entry = PyramidScoreEntry(session_team_id=st.id, clue_set_id=cs.id)
        db.session.add(entry)
    entry.is_correct = is_correct
    entry.points = points
    db.session.commit()
    log_event("score_saved", clue_set_id=cs.id, team=st.team.name, correct=is_correct, points=points)

    return jsonify({"is_correct": is_correct, "points": points,
                     "round_score": st.round_score(cs.round_id), "total_score": st.total_score()})


def admin_score_pyramid(sess, round_obj):
    """Flat 1-point scoring for pyramid clue sets. Called from admin_score for pyramid rounds."""
    clue_sets = PyramidClueSet.query.filter_by(round_id=round_obj.id).order_by(PyramidClueSet.position).all()

    if request.method == "POST":
        for st in sess.session_teams:
            for cs in clue_sets:
                is_correct = bool(request.form.get(f"st{st.id}_cs{cs.id}_correct"))
                entry = PyramidScoreEntry.query.filter_by(session_team_id=st.id, clue_set_id=cs.id).first()
                if not entry:
                    entry = PyramidScoreEntry(session_team_id=st.id, clue_set_id=cs.id)
                    db.session.add(entry)
                entry.is_correct = is_correct
                entry.points = 1 if is_correct else 0
        db.session.commit()
        log_event("bulk_score_saved", session_id=sess.id, round=round_obj.number,
                  teams=len(sess.session_teams), clue_sets=len(clue_sets))
        flash("Scores saved.")
        return redirect(url_for("admin_score", session_id=sess.id, round_number=round_obj.number))

    existing = {}
    for st in sess.session_teams:
        for cs in clue_sets:
            entry = PyramidScoreEntry.query.filter_by(session_team_id=st.id, clue_set_id=cs.id).first()
            if entry:
                existing[(st.id, cs.id)] = entry

    leaderboard = round_leaderboard(sess, round_obj)
    leaders = tied_leaders(leaderboard)
    is_tied = len(leaders) > 1

    return render_template("admin/score_pyramid.html", trivia_session=sess, round=round_obj, clue_sets=clue_sets,
                            existing=existing, leaderboard=leaderboard, is_tied=is_tied, leaders=leaders)


@app.route("/admin/session/<int:session_id>/round/<int:round_number>/score", methods=["GET", "POST"])
@admin_required
def admin_score(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)

    if round_obj.round_type == PYRAMID_ROUND_TYPE:
        return admin_score_pyramid(sess, round_obj)

    questions = Question.query.filter_by(round_id=round_obj.id).order_by(Question.section, Question.position).all()

    if request.method == "POST":
        for st in sess.session_teams:
            for q in questions:
                field = f"st{st.id}_q{q.id}"
                is_correct = bool(request.form.get(field + "_correct"))
                wager = 0
                if q.is_bonus:
                    try:
                        wager = int(request.form.get(field + "_wager", 0) or 0)
                    except ValueError:
                        wager = 0
                points = compute_points(q, is_correct, wager)

                entry = ScoreEntry.query.filter_by(session_team_id=st.id, question_id=q.id).first()
                if not entry:
                    entry = ScoreEntry(session_team_id=st.id, question_id=q.id)
                    db.session.add(entry)
                entry.is_correct = is_correct
                entry.wager = wager
                entry.points = points
        db.session.commit()
        log_event("bulk_score_saved", session_id=session_id, round=round_number,
                  teams=len(sess.session_teams), questions=len(questions))
        flash("Scores saved.")
        return redirect(url_for("admin_score", session_id=session_id, round_number=round_number))

    existing = {}
    for st in sess.session_teams:
        for q in questions:
            entry = ScoreEntry.query.filter_by(session_team_id=st.id, question_id=q.id).first()
            if entry:
                existing[(st.id, q.id)] = entry

    leaderboard = round_leaderboard(sess, round_obj)
    leaders = tied_leaders(leaderboard)
    is_tied = len(leaders) > 1

    return render_template("admin/score.html", trivia_session=sess, round=round_obj, questions=questions,
                            existing=existing, leaderboard=leaderboard, is_tied=is_tied, leaders=leaders)


# ---------- admin: tiebreakers ----------

@app.route("/admin/session/<int:session_id>/round/<int:round_number>/tiebreak", methods=["GET", "POST"])
@admin_required
def admin_tiebreak(session_id, round_number):
    sess = Session.query.get_or_404(session_id)
    round_obj = get_or_create_round(sess, round_number)
    leaderboard = round_leaderboard(sess, round_obj)
    leaders = tied_leaders(leaderboard)

    if request.method == "POST":
        question_text = request.form.get("question_text", "").strip()
        correct_answer = request.form.get("correct_answer", "").strip()
        winner_id = request.form.get("winner_session_team_id")
        tb = Tiebreak(round_id=round_obj.id, question_text=question_text,
                      correct_answer=correct_answer,
                      winner_session_team_id=winner_id or None)
        db.session.add(tb)
        db.session.commit()

        if winner_id:
            winner = SessionTeam.query.get(int(winner_id))
            tb_question = Question.query.filter_by(round_id=round_obj.id, section=SECTIONS_PER_ROUND + 1).first()
            if not tb_question:
                tb_question = Question(round_id=round_obj.id, section=SECTIONS_PER_ROUND + 1, position=1,
                                        qtype="short", text=f"[Tiebreak] {question_text}",
                                        correct_answer=correct_answer, is_bonus=False)
                db.session.add(tb_question)
                db.session.commit()
            entry = ScoreEntry.query.filter_by(session_team_id=winner.id, question_id=tb_question.id).first()
            if not entry:
                entry = ScoreEntry(session_team_id=winner.id, question_id=tb_question.id)
                db.session.add(entry)
            entry.is_correct = True
            entry.wager = 0
            entry.points = 1
            db.session.commit()

        log_event("tiebreak_recorded", session_id=session_id, round=round_number,
                  winner=winner.team.name if winner_id else None)
        flash("Tiebreaker recorded.")
        return redirect(url_for("view_session", session_id=session_id))

    return render_template("admin/tiebreak.html", trivia_session=sess, round=round_obj, leaders=leaders)


# ---------- admin: exports ----------

@app.route("/admin/session/<int:session_id>/export/scores.csv")
@admin_required
def export_scores_csv(session_id):
    sess = Session.query.get_or_404(session_id)
    rounds, standings = session_standings(sess)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Rank", "Team"] + [f"Round {r.number} ({r.round_type_label()})" for r in rounds] + ["Total"])
    for i, row in enumerate(standings, start=1):
        writer.writerow([i, row["team"]] + [row["per_round"].get(r.number, 0) for r in rounds] + [row["total"]])

    filename = f"{sess.name.replace(' ', '_')}_scores.csv"
    return Response(buf.getvalue(), mimetype="text/csv",
                     headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.route("/admin/session/<int:session_id>/export/questions.csv")
@admin_required
def export_questions_csv(session_id):
    sess = Session.query.get_or_404(session_id)
    rounds = Round.query.filter_by(session_id=sess.id).order_by(Round.number).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Round", "Round Type", "Section", "Position", "Bonus?", "Type", "Question",
                      "Choices", "Correct Answer", "Points", "Media URL"])
    for r in rounds:
        if r.round_type == PYRAMID_ROUND_TYPE:
            for cs in sorted(r.clue_sets, key=lambda c: c.position):
                clue_text = " | ".join(c.text for c in sorted(cs.clues, key=lambda c: c.order))
                writer.writerow([r.number, r.round_type_label(), "", cs.position, "", "pyramid",
                                  clue_text, "", cs.answer, 1, ""])
        else:
            for q in sorted(r.questions, key=lambda q: (q.section, q.position)):
                writer.writerow([r.number, r.round_type_label(), q.section,
                                  "bonus" if q.is_bonus else q.position, "yes" if q.is_bonus else "no",
                                  q.qtype, q.text, q.choices or "", q.correct_answer, q.points,
                                  q.media_url or ""])

    filename = f"{sess.name.replace(' ', '_')}_questions.csv"
    return Response(buf.getvalue(), mimetype="text/csv",
                     headers={"Content-Disposition": f'attachment; filename="{filename}"'})


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(debug=True, host="0.0.0.0", port=5000)
