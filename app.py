import json
import os
import random
import sqlite3
import time
import uuid
from pathlib import Path

from flask import Flask, render_template, redirect
from flask_socketio import SocketIO, emit, join_room

BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "quiz.sqlite3"
QUESTIONS_FILE = BASE_DIR / "questions.json"

ADMIN_PASSWORD = "КозловаЕЮ"

MAX_POINTS = 100

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "QUIZ_SECRET_KEY",
    uuid.uuid4().hex
)

socketio = SocketIO(app, cors_allowed_origins="*")


# --------------------------------------------------
# БАЗА ДАННЫХ
# --------------------------------------------------

def db_connect():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS players (
                player TEXT NOT NULL,
                id TEXT PRIMARY KEY,
                score INTEGER NOT NULL DEFAULT 0
            )
        """)


def save_player(pid):
    p = players[pid]

    with db_connect() as conn:
        conn.execute(
            """
            INSERT INTO players (player, id, score)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                player = excluded.player,
                score = excluded.score
            """,
            (p["nick"], pid, p["score"])
        )


def save_all_scores():
    with db_connect() as conn:
        conn.executemany(
            "UPDATE players SET score = ? WHERE id = ?",
            [
                (p["score"], pid)
                for pid, p in players.items()
            ]
        )


# --------------------------------------------------
# ВОПРОСЫ
# --------------------------------------------------

def load_questions():
    with QUESTIONS_FILE.open("r", encoding="utf-8") as f:
        questions = json.load(f)

    if not isinstance(questions, list) or not questions:
        raise ValueError(
            "questions.json должен содержать список вопросов"
        )

    for number, q in enumerate(questions, start=1):
        if not q.get("text"):
            raise ValueError(f"Нет текста вопроса №{number}")

        if not isinstance(q.get("options"), list):
            raise ValueError(f"Нет вариантов ответа №{number}")

        if len(q["options"]) < 2:
            raise ValueError(
                f"У вопроса №{number} должно быть минимум два варианта"
            )

        correct = int(q.get("correct", -1))

        if not 0 <= correct < len(q["options"]):
            raise ValueError(
                f"Неверный правильный ответ у вопроса №{number}"
            )

        if int(q.get("time", 10)) <= 0:
            raise ValueError(
                f"Время вопроса №{number} должно быть больше нуля"
            )

    return questions


QUESTIONS = load_questions()
init_db()


# --------------------------------------------------
# СОСТОЯНИЕ ИГРЫ
# --------------------------------------------------

state = {
    "phase": "lobby",
    "index": -1,
    "deadline": 0.0,
    "duration": 0
}

players = {}


def refresh_players_from_db():
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT player, id, score FROM players"
        ).fetchall()

    for row in rows:
        pid = row["id"]

        players[pid] = {
            "nick": row["player"],
            "score": int(row["score"]),
            "answered": None,
            "last_gain": 0,
            "final_elapsed": None,
            "score_before_final": None,
            "last_penalty": 0
        }


refresh_players_from_db()


# --------------------------------------------------
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# --------------------------------------------------

def public_question():
    q = QUESTIONS[state["index"]]

    return {
        "index": state["index"],
        "total": len(QUESTIONS),
        "text": q["text"],
        "options": q["options"]
    }


def remaining():
    return max(0.0, state["deadline"] - time.time())


def leaderboard(limit=None):
    rows = sorted(
        players.items(),
        key=lambda item: (
            -item[1]["score"],
            item[1]["final_elapsed"]
            if item[1]["final_elapsed"] is not None
            else float("inf"),
            item[1]["nick"].casefold()
        )
    )

    result = [
        {
            "pid": pid,
            "nick": p["nick"],
            "score": p["score"]
        }
        for pid, p in rows
    ]

    return result[:limit] if limit is not None else result


def get_nearby_players(pid):
    board = leaderboard()

    position = next(
        (
            index
            for index, row in enumerate(board)
            if row["pid"] == pid
        ),
        None
    )

    if position is None:
        return [], 0

    # Игрок плюс максимум четыре места выше и четыре ниже.
    nearby = board[
        max(0, position - 4):
        min(len(board), position + 5)
    ]

    result = []

    for index, row in enumerate(
        board[
            max(0, position - 4):
            min(len(board), position + 5)
        ],
        start=max(0, position - 4) + 1
    ):
        result.append({
            **row,
            "rank": index
        })

    return result, position + 1


def broadcast_admin_stats():
    answered = sum(
        1
        for p in players.values()
        if p["answered"] is not None
    )

    leaders = leaderboard()

    winner = (
        leaders[0]
        if state["phase"] == "finished" and leaders
        else None
    )

    socketio.emit(
        "admin_stats",
        {
            "phase": state["phase"],
            "index": state["index"],
            "total": len(QUESTIONS),
            "players": len(players),
            "answered": answered,
            "remaining": remaining(),
            "leaders": leaders,
            "winner": winner
        },
        to="admin"
    )

    socketio.emit(
        "screen_state",
        {
            "phase": state["phase"],
            "index": state["index"],
            "total": len(QUESTIONS),
            "players": len(players),
            "answered": answered,
            "remaining": remaining(),
            "duration": state["duration"],
            "question": (
                public_question()
                if state["phase"] in ("question", "results")
                else None
            ),
            "leaders": leaderboard(10),
            "winner": winner
        },
        to="screen"
    )


# --------------------------------------------------
# ЗАВЕРШЕНИЕ ВОПРОСА
# --------------------------------------------------

def close_question():
    if state["phase"] != "question":
        return

    is_final = state["index"] == len(QUESTIONS) - 1
    correct = QUESTIONS[state["index"]]["correct"]

    # На финальном вопросе разбираем равенство,
    # которое было у игроков до начала финала.
    if is_final:
        groups = {}

        for pid, p in players.items():
            previous_score = p["score_before_final"]

            if previous_score is None:
                continue

            groups.setdefault(
                previous_score,
                []
            ).append((pid, p))

        for group in groups.values():
            correct_answers = [
                (pid, p)
                for pid, p in group
                if p["answered"] == correct
            ]

            if len(correct_answers) > 1:
                fastest_pid, fastest_player = min(
                    correct_answers,
                    key=lambda item: (
                        item[1]["final_elapsed"]
                        if item[1]["final_elapsed"] is not None
                        else float("inf")
                    )
                )

                for pid, p in correct_answers:
                    if pid == fastest_pid:
                        continue

                    p["score"] = max(0, p["score"] - 1)
                    p["last_penalty"] = 1

                    save_player(pid)

    state["phase"] = "results"

    # После возможного штрафа формируем окончательный рейтинг.
    for pid, p in players.items():
        nearby, rank = get_nearby_players(pid)

        socketio.emit(
            "question_result",
            {
                "correct": correct,
                "your_answer": p["answered"],
                "gain": p["last_gain"],
                "score": p["score"],
                "rank": rank,
                "of": len(players),
                "nearby": nearby,
                "penalty": p["last_penalty"]
            },
            to=pid
        )

    broadcast_admin_stats()


# --------------------------------------------------
# ТАЙМЕР
# --------------------------------------------------

def timer_watcher(question_index):
    while True:
        socketio.sleep(0.25)

        if (
            state["phase"] != "question"
            or state["index"] != question_index
        ):
            return

        if remaining() <= 0:
            close_question()
            return

        broadcast_admin_stats()


# --------------------------------------------------
# СТРАНИЦЫ
# --------------------------------------------------

@app.route("/")
def player_page():
    return render_template("player.html")


@app.route("/admin")
def admin_page():
    return render_template("admin.html")


@app.route("/screen")
def screen_page():
    return redirect("/?screen=1")


# --------------------------------------------------
# ПОДКЛЮЧЕНИЕ ИГРОКОВ
# --------------------------------------------------

@socketio.on("join")
def on_join(data):
    pid = data.get("pid")

    if pid and pid in players:
        pass

    else:
        nick = (
            data.get("nick") or "Гость"
        ).strip()[:16] or "Гость"

        pid = uuid.uuid4().hex[:8]
        tag = random.randint(1000, 9999)

        display_name = f"{tag}"

        players[pid] = {
            "nick": display_name,
            "score": 0,
            "answered": None,
            "last_gain": 0,
            "final_elapsed": None,
            "score_before_final": None,
            "last_penalty": 0
        }

        save_player(pid)

    join_room(pid)

    p = players[pid]

    emit(
        "joined",
        {
            "pid": pid,
            "nick": p["nick"],
            "score": p["score"]
        }
    )

    if state["phase"] == "question":
        emit(
            "question",
            {
                **public_question(),
                "remaining": remaining(),
                "duration": state["duration"],
                "already_answered": (
                    p["answered"] is not None
                )
            }
        )

    elif state["phase"] == "finished":
        leaders = leaderboard()

        emit(
            "finished",
            {
                "winner": leaders[0] if leaders else None,
                "leaders": leaders[:10],
                "your_score": p["score"]
            }
        )

    elif state["phase"] == "results":
        correct = QUESTIONS[state["index"]]["correct"]
        nearby, rank = get_nearby_players(pid)

        emit(
            "question_result",
            {
                "correct": correct,
                "your_answer": p["answered"],
                "gain": p["last_gain"],
                "score": p["score"],
                "rank": rank,
                "of": len(players),
                "nearby": nearby,
                "penalty": p["last_penalty"]
            }
        )

    broadcast_admin_stats()


# --------------------------------------------------
# ОТВЕТ ИГРОКА
# --------------------------------------------------

@socketio.on("answer")
def on_answer(data):
    pid = data.get("pid")
    p = players.get(pid)

    if (
        not p
        or state["phase"] != "question"
        or p["answered"] is not None
    ):
        return

    try:
        choice = int(data.get("choice"))
        elapsed = float(
            data.get("elapsed", state["duration"])
        )

    except (TypeError, ValueError):
        return

    options = QUESTIONS[state["index"]]["options"]

    if not 0 <= choice < len(options):
        return

    elapsed = min(
        max(elapsed, 0.0),
        float(state["duration"])
    )

    p["answered"] = choice

    if choice == QUESTIONS[state["index"]]["correct"]:
        gain = round(
            MAX_POINTS
            * (state["duration"] - elapsed)
            / state["duration"]
        )
    else:
        gain = 0

    p["last_gain"] = gain
    p["score"] += gain

    if state["index"] == len(QUESTIONS) - 1:
        p["final_elapsed"] = elapsed

    save_player(pid)

    emit("answer_accepted")

    broadcast_admin_stats()

    if players and all(
        player["answered"] is not None
        for player in players.values()
    ):
        close_question()


# --------------------------------------------------
# БОЛЬШОЙ ЭКРАН
# --------------------------------------------------

@socketio.on("screen_join")
def on_screen_join():
    join_room("screen")
    broadcast_admin_stats()


# --------------------------------------------------
# АДМИНИСТРАТОР
# --------------------------------------------------

@socketio.on("admin_join")
def on_admin_join(data):
    if data.get("password") != ADMIN_PASSWORD:
        emit("admin_denied")
        return

    join_room("admin")
    emit("admin_ok")
    broadcast_admin_stats()


def is_admin(data):
    return data.get("password") == ADMIN_PASSWORD


@socketio.on("admin_next")
def on_admin_next(data):
    if not is_admin(data):
        return

    if state["phase"] == "question":
        close_question()
        return

    if state["index"] + 1 >= len(QUESTIONS):
        state["phase"] = "finished"

        leaders = leaderboard()

        socketio.emit(
            "finished",
            {
                "winner": leaders[0] if leaders else None,
                "leaders": leaders[:10]
            }
        )

        broadcast_admin_stats()
        return

    state["index"] += 1

    q = QUESTIONS[state["index"]]

    state["phase"] = "question"
    state["duration"] = int(q.get("time", 10))
    state["deadline"] = time.time() + state["duration"]

    is_final = state["index"] == len(QUESTIONS) - 1

    for p in players.values():
        p["answered"] = None
        p["last_gain"] = 0
        p["last_penalty"] = 0

        if is_final:
            p["score_before_final"] = p["score"]
            p["final_elapsed"] = None

    socketio.emit(
        "question",
        {
            **public_question(),
            "remaining": state["duration"],
            "duration": state["duration"],
            "already_answered": False
        }
    )

    socketio.start_background_task(
        timer_watcher,
        state["index"]
    )

    broadcast_admin_stats()


@socketio.on("admin_extend")
def on_admin_extend(data):
    if (
        not is_admin(data)
        or state["phase"] != "question"
    ):
        return

    try:
        extra = max(
            1,
            min(int(data.get("seconds", 5)), 120)
        )

    except (TypeError, ValueError):
        return

    state["deadline"] += extra

    socketio.emit(
        "time_extended",
        {
            "remaining": remaining(),
            "extra": extra
        }
    )

    broadcast_admin_stats()


@socketio.on("admin_skip")
def on_admin_skip(data):
    if is_admin(data):
        close_question()


@socketio.on("admin_reset")
def on_admin_reset(data):
    if not is_admin(data):
        return

    state.update(
        phase="lobby",
        index=-1,
        deadline=0.0,
        duration=0
    )

    for p in players.values():
        p.update(
            score=0,
            answered=None,
            last_gain=0,
            final_elapsed=None,
            score_before_final=None,
            last_penalty=0
        )

    save_all_scores()

    socketio.emit("reset")
    broadcast_admin_stats()


# --------------------------------------------------
# ЗАПУСК
# --------------------------------------------------

if __name__ == "__main__":
    print("Новогодний квиз запущен.")
    print("Админ-пароль задаётся через QUIZ_ADMIN_PASSWORD.")

    socketio.run(
        app,
        host="0.0.0.0",
        port=80
    )