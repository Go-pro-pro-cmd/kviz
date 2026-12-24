
import asyncio
import argparse
import time
import statistics

import socketio


URL = "http://127.0.0.1:80"

stats = {
    "joined": 0,
    "answers": 0,
    "results": 0,
    "errors": [],
    "times": []
}

clients = []


async def connect_player(number, semaphore):
    async with semaphore:
        sio = socketio.AsyncClient(
            reconnection=False,
            logger=False,
            engineio_logger=False
        )

        joined = asyncio.get_running_loop().create_future()
        player = {"pid": None, "answered": False}

        @sio.on("joined")
        async def on_joined(data):
            player["pid"] = data["pid"]

            if not joined.done():
                joined.set_result(data)

        @sio.on("question")
        async def on_question(data):
            if player["answered"] or not player["pid"]:
                return

            player["answered"] = True

            await sio.emit("answer", {
                "pid": player["pid"],
                "choice": 0,
                "elapsed": float(data.get("duration", 10))
            })

        @sio.on("answer_accepted")
        async def on_answer_accepted():
            stats["answers"] += 1

        @sio.on("question_result")
        async def on_result(data):
            stats["results"] += 1

        started = time.perf_counter()

        try:
            await sio.connect(URL, wait_timeout=20)

            await sio.emit("join", {
                "nick": f"Тест{number:04d}"
            })

            await asyncio.wait_for(joined, timeout=20)

            stats["times"].append(
                time.perf_counter() - started
            )
            stats["joined"] += 1
            clients.append(sio)

        except Exception as error:
            stats["errors"].append(
                f"Игрок {number}: {error}"
            )

            if sio.connected:
                await sio.disconnect()


async def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--players", type=int, default=1500)
    parser.add_argument("--rate", type=float, default=25)
    parser.add_argument("--hold", type=int, default=120)

    args = parser.parse_args()

    semaphore = asyncio.Semaphore(100)

    print(f"Цель: {args.players} игроков")
    print(f"Скорость подключения: {args.rate}/сек")
    print("Начинаем подключение...")

    tasks = []

    for number in range(1, args.players + 1):
        tasks.append(asyncio.create_task(
            connect_player(number, semaphore)
        ))

        await asyncio.sleep(1 / args.rate)

    await asyncio.gather(*tasks)

    print("\nПодключение завершено.")
    print(f"Успешно вошли: {stats['joined']}")
    print(f"Ошибок: {len(stats['errors'])}")

    if stats["times"]:
        times = sorted(stats["times"])

        print(
            "Среднее подключение:",
            round(statistics.mean(times), 3), "сек"
        )
        print(
            "Медиана:",
            round(statistics.median(times), 3), "сек"
        )
        print(
            "95-й процентиль:",
            round(times[int((len(times) - 1) * 0.95)], 3),
            "сек"
        )

    print(
        f"\nИгроки подключены. "
        f"В течение {args.hold} секунд можно запустить вопрос."
    )

    print("Когда администратор запустит вопрос,")
    print("все тестовые игроки автоматически отправят ответ.")

    await asyncio.sleep(args.hold)

    print("\nРЕЗУЛЬТАТЫ")
    print(f"Подключено: {stats['joined']}")
    print(f"Принято ответов: {stats['answers']}")
    print(f"Получено результатов: {stats['results']}")
    print(f"Ошибок: {len(stats['errors'])}")

    if stats["errors"]:
        print("\nПервые ошибки:")
        for error in stats["errors"][:20]:
            print(error)

    print("\nОтключаем тестовых игроков...")

    await asyncio.gather(
        *(client.disconnect() for client in clients),
        return_exceptions=True
    )

    print("Тест завершён.")


if __name__ == "__main__":
    asyncio.run(main())
