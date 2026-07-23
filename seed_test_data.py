"""Populate trivia.db with realistic test data. Wipes and recreates the schema first."""
import random
from datetime import date, timedelta

from app import app, compute_points
from models import (
    db, Tournament, Team, Session, SessionTeam, Round, Question, ScoreEntry, Tiebreak,
    PyramidClueSet, PyramidClue, PyramidScoreEntry,
)

random.seed(42)

TEAM_NAMES = [
    "Quiz Pistols", "Alt-Trivia Fact-tion", "The Answer is 42",
    "Buzzer Beaters", "Sherlock Homies", "Les Quizerables",
]

MC_QUESTIONS = [
    ("What is the capital of Australia?", "A. Sydney\nB. Canberra\nC. Melbourne\nD. Perth", "B. Canberra"),
    ("Which planet is known as the Red Planet?", "A. Venus\nB. Jupiter\nC. Mars\nD. Saturn", "C. Mars"),
    ("Who wrote 'Romeo and Juliet'?", "A. Dickens\nB. Shakespeare\nC. Austen\nD. Hemingway", "B. Shakespeare"),
    ("What is the chemical symbol for gold?", "A. Go\nB. Gd\nC. Au\nD. Ag", "C. Au"),
    ("How many continents are there?", "A. 5\nB. 6\nC. 7\nD. 8", "C. 7"),
    ("What year did the Titanic sink?", "A. 1912\nB. 1905\nC. 1920\nD. 1898", "A. 1912"),
    ("Which ocean is the largest?", "A. Atlantic\nB. Indian\nC. Arctic\nD. Pacific", "D. Pacific"),
    ("What is the tallest mountain in the world?", "A. K2\nB. Everest\nC. Denali\nD. Kilimanjaro", "B. Everest"),
]

SHORT_QUESTIONS = [
    ("What is the square root of 144?", "12"),
    ("In what year did World War II end?", "1945"),
    ("What is the largest organ in the human body?", "Skin"),
    ("What currency is used in Japan?", "Yen"),
    ("Who painted the Mona Lisa?", "Leonardo da Vinci"),
    ("What is the smallest prime number?", "2"),
    ("What gas do plants absorb from the atmosphere?", "Carbon dioxide"),
    ("How many strings does a standard guitar have?", "6"),
]

JEOPARDY_CLUES = [
    ("This 16th president signed the Emancipation Proclamation.", "Who is Abraham Lincoln?"),
    ("This is the freezing point of water in Fahrenheit.", "What is 32?"),
    ("This author wrote '1984' and 'Animal Farm'.", "Who is George Orwell?"),
    ("This is the longest river in the world.", "What is the Nile?"),
    ("This element has the atomic number 1.", "What is hydrogen?"),
    ("This Beatle was known as the 'quiet one'.", "Who is George Harrison?"),
]

PYRAMID_SETS = [
    ("Paris", ["This European capital sits on the Seine.",
               "It's home to a famous iron tower built in 1889.",
               "The Louvre museum is located here."]),
    ("Albert Einstein", ["This scientist developed the theory of relativity.",
                          "He won the Nobel Prize in Physics in 1921.",
                          "His famous equation is E=mc^2."]),
    ("The Great Barrier Reef", ["This is the world's largest coral reef system.",
                                 "It's located off the coast of Queensland.",
                                 "It's visible from outer space."]),
]

ROUND_TYPE_PLAN = ["mc", "jeopardy", "pyramid"]  # rounds 1, 2, 3


def add_questions_for_round(round_obj, bank, qtype, bonus_positions):
    """bonus_positions: set of (section, index) 0-based within section that should be bonus questions."""
    q_idx = 0
    position = 1
    for section in (1, 2, 3):
        section_position = 1
        for i in range(5):
            is_bonus = (section, i) in bonus_positions
            item = bank[q_idx % len(bank)]
            q_idx += 1
            if qtype == "mc":
                text, choices, answer = item
            else:
                text, answer = item
                choices = None
            q = Question(
                round_id=round_obj.id, section=section, position=section_position,
                qtype=qtype, text=text, choices=choices, correct_answer=answer,
                is_bonus=is_bonus, points=1 if is_bonus else random.choice([1, 2, 3]),
            )
            db.session.add(q)
            section_position += 1
    db.session.commit()


def score_round_fixed(sess, round_obj):
    questions = Question.query.filter_by(round_id=round_obj.id).order_by(Question.section, Question.position).all()
    for st in sess.session_teams:
        for q in questions:
            is_correct = random.random() < 0.65
            wager = random.choice([2, 3, 5, 5, 8]) if q.is_bonus else 0
            points = compute_points(q, is_correct, wager)
            db.session.add(ScoreEntry(session_team_id=st.id, question_id=q.id,
                                       is_correct=is_correct, wager=wager, points=points))
    db.session.commit()


def score_pyramid_round(sess, round_obj):
    clue_sets = PyramidClueSet.query.filter_by(round_id=round_obj.id).all()
    for st in sess.session_teams:
        for cs in clue_sets:
            is_correct = random.random() < 0.5
            db.session.add(PyramidScoreEntry(session_team_id=st.id, clue_set_id=cs.id,
                                              is_correct=is_correct, points=1 if is_correct else 0))
    db.session.commit()


def build_session(tournament, name, day, teams):
    sess = Session(name=name, date=day, tournament_id=tournament.id if tournament else None)
    db.session.add(sess)
    db.session.commit()

    for st_team in teams:
        db.session.add(SessionTeam(session_id=sess.id, team_id=st_team.id))
    db.session.commit()

    for n, rtype in enumerate(ROUND_TYPE_PLAN, start=1):
        round_obj = Round(session_id=sess.id, number=n, round_type=rtype)
        db.session.add(round_obj)
        db.session.commit()

        if rtype == "mc":
            # scatter two bonus questions across sections 1 and 2 (no longer restricted)
            add_questions_for_round(round_obj, MC_QUESTIONS, "mc", bonus_positions={(1, 4), (2, 2)})
        elif rtype == "jeopardy":
            add_questions_for_round(round_obj, JEOPARDY_CLUES, "short", bonus_positions={(3, 0), (3, 4)})
        elif rtype == "pyramid":
            for i, (answer, clues) in enumerate(PYRAMID_SETS, start=1):
                cs = PyramidClueSet(round_id=round_obj.id, position=i, answer=answer)
                db.session.add(cs)
                db.session.commit()
                for order, clue_text in enumerate(clues, start=1):
                    db.session.add(PyramidClue(clue_set_id=cs.id, order=order, text=clue_text))
            db.session.commit()

    db.session.commit()

    # score the two scorable rounds (skip pyramid until after, uses separate model)
    for round_obj in Round.query.filter_by(session_id=sess.id).order_by(Round.number).all():
        if round_obj.round_type == "pyramid":
            score_pyramid_round(sess, round_obj)
        else:
            score_round_fixed(sess, round_obj)

    # tiebreak example on round 1
    round1 = Round.query.filter_by(session_id=sess.id, number=1).first()
    leaderboard = sorted(sess.session_teams, key=lambda st: st.round_score(round1.id), reverse=True)
    if len(leaderboard) >= 2:
        tb = Tiebreak(round_id=round1.id, question_text="Name all 7 continents in alphabetical order.",
                      correct_answer="Africa, Antarctica, Asia, Australia, Europe, North America, South America",
                      winner_session_team_id=leaderboard[0].id)
        db.session.add(tb)
        db.session.commit()

    return sess


def main():
    with app.app_context():
        db.drop_all()
        db.create_all()

        tournament = Tournament(name="Summer Pub Quiz League", is_active=True)
        db.session.add(tournament)
        db.session.commit()

        teams = []
        for name in TEAM_NAMES:
            t = Team(name=name)
            db.session.add(t)
            teams.append(t)
        db.session.commit()

        today = date.today()
        session_a = build_session(tournament, "Week 1: Kickoff Night", today - timedelta(days=14), teams[:5])
        session_b = build_session(tournament, "Week 2: Rematch", today - timedelta(days=7), teams[1:])

        # a standalone one-off session not part of the tournament
        standalone = build_session(None, "Friday Night Trivia (One-off)", today, teams[:4])

        print("Seed complete.")
        print(f"Tournament: {tournament.name} (id={tournament.id})")
        for s in (session_a, session_b, standalone):
            print(f"  Session: {s.name} (id={s.id}) teams={len(s.session_teams)}")


if __name__ == "__main__":
    main()
