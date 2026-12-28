import os
from concurrent.futures import ThreadPoolExecutor

import store
from fin_agents import logic, reconcile
from fin_agents.core import Context, NeedInput, NeedReview, UserError
from library import Library


PIPELINES = {"logic": logic.STEPS, "reconcile": reconcile.STEPS}
pool = ThreadPoolExecutor(max_workers=int(os.getenv("FIN_WORKERS", "4")))


def submit(run_id):
    pool.submit(execute, run_id)


def execute(run_id):
    run = store.claim_run(run_id)
    if not run:
        return
    steps = PIPELINES[run["kind"]]
    current = {"title": ""}

    def log(text, data=None):
        store.add_event(run_id, current["title"], text, data)

    try:
        context = Context(run, store.load_profiles(run["account_id"]), Library(run["account_id"], log), log)
        if not context.profiles:
            raise UserError("Добавьте подключение к данным и повторите шаг")
        state = context.state
        while state["step"] < len(steps):
            current["title"], step = steps[state["step"]]
            log("Начало шага")
            step(context)
            state["step"] += 1
            status = "ok" if state["step"] == len(steps) else "running"
            if not store.save_run(run_id, status, state):
                return
    except NeedInput as pause:
        log("Нужен ответ пользователя", pause.question)
        store.save_run(run_id, "needs_input", context.state, pause.question)
    except NeedReview:
        log("Нужно выбрать проверки")
        store.save_run(run_id, "awaiting_review", context.state)
    except (UserError, ValueError) as error:
        fail(run_id, log, str(error))
    except Exception as error:
        fail(run_id, log, f"Ошибка выполнения, {type(error).__name__}, {str(error)[:300]}")


def fail(run_id, log, message):
    log("Шаг не выполнен", {"error": message})
    store.save_run(run_id, "error", error=message)
