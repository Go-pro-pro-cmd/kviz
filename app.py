import hmac
import json
import math
import os
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from flask import Flask, redirect, render_template, request
from flask_socketio import SocketIO, emit, join_room

BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "quiz.sqlite3"
QUESTIONS_FILE = BASE_DIR / "questions.json"

PORT = int(os.environ.get("QUIZ_PORT", "80"))

ADMIN_PASSWORD = "КозловаЕЮ"
PASSWORD_GENERATED = not ADMIN_PASSWORD
if PASSWORD_GENERATED:
    ADMIN_PASSWORD = secrets.token_hex(3)

MAX_POINTS = 100          # очки за мгновенный верный ответ
MIN_CORRECT_POINTS = 5    # верный ответ в добавленное время не обнуляется
GRACE_SECONDS = 1.5       # запас на задержку сети после окончания таймера
NEXT_GUARD_SECONDS = 2.0  # защита от двойного клика ведущего

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("QUIZ_SECRET_KEY", secrets.token_hex(16))
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# Один общий замок: обработчики и таймер работают в разных потоках.
lock = threading.RLock()


# --------------------------------------------------
# БАЗА ДАННЫХ: ровно три колонки (player, id, score)
# id выдаётся базой по порядку: 1, 2, 3, ... и не повторяется
# score хранится точным числом, игрокам показывается целое
# --------------------------------------------------

def db_connect():
    conn = sqlite3.connect(DATABASE, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    # Если база осталась от старой версии (id был текстом), откладываем её в сторону.
    if DATABASE.exists():
        with closing(db_connect()) as conn:
            cols = {
                row["name"]: row["type"].upper()
                for row in conn.execute("PRAGMA table_info(players)")
            }
        if cols and (cols.get("id") != "INTEGER" or cols.get("score") != "REAL"):
            DATABASE.rename(
                DATABASE.with_name(f"quiz_old_{int(time.time())}.sqlite3")
            )

    with closing(db_connect()) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS players (
                    player TEXT NOT NULL,
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    score REAL NOT NULL DEFAULT 0
                )
            """)


def create_player_row(nick):
    with closing(db_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO players (player, score) VALUES ('', 0)"
        )
        row_id = cur.lastrowid
        name = f"{nick} #{row_id}" if nick else f"Игрок {row_id}"
        conn.execute(
            "UPDATE players SET player = ? WHERE id = ?", (name, row_id)
        )
    return row_id, name


def save_player(pid):
    p = players[pid]
    with closing(db_connect()) as conn, conn:
        conn.execute(
            "UPDATE players SET player = ?, score = ? WHERE id = ?",
            (p["nick"], p["score"], int(pid)),
        )


def save_all_scores():
    with closing(db_connect()) as conn, conn:
        conn.executemany(
            "UPDATE players SET score = ? WHERE id = ?",
            [(p["score"], int(pid)) for pid, p in players.items()],
        )


def delete_players(pids):
    if not pids:
        return
    with closing(db_connect()) as conn, conn:
        conn.executemany(
            "DELETE FROM players WHERE id = ?", [(int(pid),) for pid in pids]
        )


# --------------------------------------------------
# ВОПРОСЫ
# --------------------------------------------------

def load_questions():
    with QUESTIONS_FILE.open("r", encoding="utf-8") as f:
        questions = json.load(f)

    if not isinstance(questions, list) or not questions:
        raise ValueError("questions.json должен содержать список вопросов")

    for number, q in enumerate(questions, start=1):
        if not q.get("text"):
            raise ValueError(f"Нет текста вопроса №{number}")

        if not isinstance(q.get("options"), list) or len(q["options"]) < 2:
            raise ValueError(f"У вопроса №{number} нужно минимум два варианта")

        correct = int(q.get("correct", -1))
        if not 0 <= correct < len(q["options"]):
            raise ValueError(f"Неверный правильный ответ у вопроса №{number}")

        seconds = int(q.get("time", 10))
        if seconds <= 0:
            raise ValueError(f"Время вопроса №{number} должно быть больше нуля")

        q["correct"] = correct
        q["time"] = seconds

    return questions


# --------------------------------------------------
# СОСТОЯНИЕ
# --------------------------------------------------

state = {
    "phase": "lobby",   # lobby | question | results | finished
    "index": -1,
    "deadline": 0.0,
    "duration": 0,
    "started_at": 0.0,
    "changed_at": 0.0,
    "token": 0,
}

players = {}      # pid (строка) -> данные игрока
sid_to_pid = {}   # подключение -> pid (кто сейчас онлайн)


def new_player(nick, score=0.0):
    return {
        "nick": nick,
        "score": float(score),   # точные очки, с долями
        "answered": None,
        "last_gain": 0,
        "correct": 0,            # число верных ответов в этой игре
        "final_elapsed": None,   # время верного ответа на последний вопрос
    }


def load_players():
    with closing(db_connect()) as conn:
        rows = conn.execute("SELECT player, id, score FROM players").fetchall()
    for row in rows:
        players[str(row["id"])] = new_player(row["player"], row["score"])


init_db()
QUESTIONS = load_questions()
load_players()


# --------------------------------------------------
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# --------------------------------------------------

def shown(value):
    """Очки так, как их видят игроки: целое число."""
    return int(math.floor(value + 0.5))


def connected_pids():
    return {pid for pid in sid_to_pid.values() if pid in players}


def remaining():
    return max(0.0, state["deadline"] - time.time())


def public_question():
    q = QUESTIONS[state["index"]]
    return {
        "index": state["index"],
        "total": len(QUESTIONS),
        "text": q["text"],
        "options": q["options"],
    }


def rank_key(item):
    """Порядок мест. Ничья невозможна: последний ключ (id) у всех разный.

    1) точные очки, 2) больше верных ответов,
    3) быстрее верный ответ на финальный вопрос, 4) раньше зашёл в игру.
    Ничего не вычитается: игроки видят обычные очки.
    """
    pid, p = item
    t = p["final_elapsed"]
    return (
        -round(p["score"], 6),
        -p["correct"],
        t if t is not None else math.inf,
        int(pid),
    )


def leaderboard(limit=None):
    rows = sorted(players.items(), key=rank_key)
    result = [
        {
            "pid": pid,
            "nick": p["nick"],
            "score": shown(p["score"]),
            "place": place,
        }
        for place, (pid, p) in enumerate(rows, start=1)
    ]
    return result[:limit] if limit is not None else result


def nearby_for(pid, board):
    position = next(
        (i for i, row in enumerate(board) if row["pid"] == pid), None
    )
    if position is None:
        return [], 0

    start = max(0, position - 4)
    nearby = [
        {**row, "rank": row["place"]}
        for row in board[start:position + 5]
    ]
    return nearby, position + 1


def broadcast_admin_stats():
    with lock:
        online = connected_pids()
        answered = sum(
            1 for pid in online if players[pid]["answered"] is not None
        )
        leaders = leaderboard()
        winner = (
            leaders[0] if state["phase"] == "finished" and leaders else None
        )
        left = remaining()

        socketio.emit(
            "admin_stats",
            {
                "phase": state["phase"],
                "index": state["index"],
                "total": len(QUESTIONS),
                "players": len(online),
                "registered": len(players),
                "answered": answered,
                "remaining": left,
                "leaders": leaders,
                "winner": winner,
            },
            to="admin",
        )

        socketio.emit(
            "screen_state",
            {
                "phase": state["phase"],
                "index": state["index"],
                "total": len(QUESTIONS),
                "players": len(online),
                "answered": answered,
                "remaining": left,
                "duration": state["duration"],
                "question": (
                    public_question()
                    if state["phase"] in ("question", "results")
                    else None
                ),
                "leaders": leaders[:10],
                "winner": winner,
            },
            to="screen",
        )


# --------------------------------------------------
# ЗАВЕРШЕНИЕ ВОПРОСА И ТАЙМЕР
# --------------------------------------------------

def close_question():
    with lock:
        if state["phase"] != "question":
            return

        state["phase"] = "results"
        state["changed_at"] = time.time()

        correct = QUESTIONS[state["index"]]["correct"]
        board = leaderboard()

        for pid, p in list(players.items()):
            nearby, rank = nearby_for(pid, board)
            socketio.emit(
                "question_result",
                {
                    "correct": correct,
                    "your_answer": p["answered"],
                    "gain": p["last_gain"],
                    "score": shown(p["score"]),
                    "rank": rank,
                    "of": len(players),
                    "nearby": nearby,
                },
                to=pid,
            )

        broadcast_admin_stats()


def timer_watcher(token):
    while True:
        socketio.sleep(0.25)

        with lock:
            if state["phase"] != "question" or state["token"] != token:
                return

            if time.time() >= state["deadline"] + GRACE_SECONDS:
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
# ИГРОКИ
# --------------------------------------------------

@socketio.on("join")
def on_join(data):
    data = data if isinstance(data, dict) else {}

    with lock:
        raw = data.get("pid")
        pid = str(raw) if raw not in (None, "") else None

        # Тот же человек вернулся (обновил страницу) либо дважды нажал «Войти».
        if pid is None or pid not in players:
            pid = sid_to_pid.get(request.sid)

        if pid is None or pid not in players:
            nick = str(data.get("nick") or "").strip()[:16]
            row_id, name = create_player_row(nick)
            pid = str(row_id)
            players[pid] = new_player(name)

        sid_to_pid[request.sid] = pid
        join_room(pid)

        p = players[pid]

        emit(
            "joined",
            {"pid": pid, "nick": p["nick"], "score": shown(p["score"])},
        )

        phase = state["phase"]

        if phase == "question":
            emit(
                "question",
                {
                    **public_question(),
                    "remaining": remaining(),
                    "duration": state["duration"],
                    "already_answered": p["answered"] is not None,
                },
            )

        elif phase == "finished":
            leaders = leaderboard()
            emit(
                "finished",
                {
                    "winner": leaders[0] if leaders else None,
                    "leaders": leaders[:10],
                    "your_score": shown(p["score"]),
                },
            )

        elif phase == "results":
            board = leaderboard()
            nearby, rank = nearby_for(pid, board)
            emit(
                "question_result",
                {
                    "correct": QUESTIONS[state["index"]]["correct"],
                    "your_answer": p["answered"],
                    "gain": p["last_gain"],
                    "score": shown(p["score"]),
                    "rank": rank,
                    "of": len(players),
                    "nearby": nearby,
                },
            )

        broadcast_admin_stats()


@socketio.on("disconnect")
def on_disconnect(*args):
    with lock:
        sid_to_pid.pop(request.sid, None)
        broadcast_admin_stats()


@socketio.on("answer")
def on_answer(data):
    if not isinstance(data, dict):
        return

    with lock:
        pid = str(data.get("pid"))
        p = players.get(pid)

        if p is None or state["phase"] != "question" or p["answered"] is not None:
            return

        if time.time() > state["deadline"] + GRACE_SECONDS:
            return

        try:
            choice = int(data.get("choice"))
            elapsed = float(data.get("elapsed", state["duration"]))
        except (TypeError, ValueError):
            return

        if not math.isfinite(elapsed):
            return

        question = QUESTIONS[state["index"]]

        if not 0 <= choice < len(question["options"]):
            return

        duration = float(state["duration"])
        elapsed = min(max(elapsed, 0.0), duration)

        p["answered"] = choice

        if choice == question["correct"]:
            gain_exact = max(
                MIN_CORRECT_POINTS,
                MAX_POINTS * (duration - elapsed) / duration,
            )
            p["correct"] += 1

            if state["index"] == len(QUESTIONS) - 1:
                p["final_elapsed"] = elapsed
        else:
            gain_exact = 0.0

        # Игрок видит целые числа, и они всегда сходятся с его итогом.
        before = shown(p["score"])
        p["score"] += gain_exact
        p["last_gain"] = shown(p["score"]) - before

        save_player(pid)
        emit("answer_accepted")

        online = connected_pids()

        if online and all(players[x]["answered"] is not None for x in online):
            close_question()
        else:
            broadcast_admin_stats()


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

def is_admin(data):
    if not isinstance(data, dict):
        return False
    given = str(data.get("password", "")).encode("utf-8")
    return hmac.compare_digest(given, ADMIN_PASSWORD.encode("utf-8"))


@socketio.on("admin_join")
def on_admin_join(data):
    if not is_admin(data):
        emit("admin_denied")
        return

    join_room("admin")
    emit("admin_ok")
    broadcast_admin_stats()


@socketio.on("admin_next")
def on_admin_next(data):
    if not is_admin(data):
        return

    with lock:
        now = time.time()

        # Двойной клик не должен сразу закрыть или пропустить вопрос.
        if now - state["changed_at"] < NEXT_GUARD_SECONDS:
            return

        if state["phase"] == "question":
            close_question()
            return

        if state["index"] + 1 >= len(QUESTIONS):
            if state["phase"] != "finished":
                state["phase"] = "finished"
                state["changed_at"] = now
                leaders = leaderboard()
                socketio.emit(
                    "finished",
                    {
                        "winner": leaders[0] if leaders else None,
                        "leaders": leaders[:10],
                    },
                )
            broadcast_admin_stats()
            return

        state["index"] += 1
        q = QUESTIONS[state["index"]]

        state["phase"] = "question"
        state["duration"] = q["time"]
        state["started_at"] = now
        state["changed_at"] = now
        state["deadline"] = now + state["duration"]
        state["token"] += 1

        for p in players.values():
            p["answered"] = None
            p["last_gain"] = 0

        socketio.emit(
            "question",
            {
                **public_question(),
                "remaining": state["duration"],
                "duration": state["duration"],
                "already_answered": False,
            },
        )

        socketio.start_background_task(timer_watcher, state["token"])
        broadcast_admin_stats()


@socketio.on("admin_extend")
def on_admin_extend(data):
    if not is_admin(data):
        return

    with lock:
        if state["phase"] != "question":
            return

        try:
            extra = max(1, min(int(data.get("seconds", 5)), 120))
        except (TypeError, ValueError):
            return

        state["deadline"] += extra

        socketio.emit(
            "time_extended", {"remaining": remaining(), "extra": extra}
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

    with lock:
        state.update(
            phase="lobby",
            index=-1,
            deadline=0.0,
            duration=0,
            started_at=0.0,
            changed_at=time.time(),
            token=state["token"] + 1,
        )

        # Отключённые игроки (в том числе тестовые) убираются из списка.
        online = connected_pids()
        ghosts = [pid for pid in players if pid not in online]

        for pid in ghosts:
            del players[pid]

        delete_players(ghosts)

        for p in players.values():
            p.update(
                score=0.0,
                answered=None,
                last_gain=0,
                correct=0,
                final_elapsed=None,
            )

        save_all_scores()

        socketio.emit("reset")
        broadcast_admin_stats()


# --------------------------------------------------
# ЗАПУСК
# --------------------------------------------------

if __name__ == "__main__":
    print("Новогодний квиз запущен.")
    suffix = "" if PORT == 80 else f":{PORT}"
    print(f"Игроки:  http://АДРЕС{suffix}/   (в QR-коде должен быть именно этот адрес)")
    print(f"Админка: http://АДРЕС{suffix}/admin")
    print(f"Экран:   http://АДРЕС{suffix}/screen")

    if PASSWORD_GENERATED:
        print(f"Пароль администратора на этот запуск: {ADMIN_PASSWORD}")
        print("Чтобы задать свой, установите QUIZ_ADMIN_PASSWORD.")

    socketio.run(app, host="0.0.0.0", port=PORT, allow_unsafe_werkzeug=True)
