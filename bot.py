"""Orbit — Telegram bridge to the shared main Antigravity chat + DeepSeek fallback.

Features:
  * Shares one persistent main conversation (`main_conversation_id`) with desktop CLI;
  * Automatic fallback to DeepSeek V4.1 Flash 1214 (via OpenCode) with MEMORY.md;
  * Interactive /menu control panel with inline buttons + full Telegram slash menu;
  * /remember [fact] memory sync via DeepSeek 1214 (+ daily 23:00 systemd timer);
  * Autonomous /heal diagnostics that work even if all LLMs are offline;
  * Direct text & voice chat (local faster-whisper, default: `small`).
"""

from __future__ import annotations

import io
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time

import requests

from brain import ALLOWED_MODES, BrainError, MEMORY_FILE, OrbitBrain, run_healthcheck
from memory_sync import sync_memory

STATE_DIR = pathlib.Path(os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local/state")) / "orbit-agent-bridge"
STATE_DIR.mkdir(parents=True, exist_ok=True)
TOKEN_FILE = pathlib.Path(os.environ.get("ORBIT_TOKEN_FILE", pathlib.Path.home() / ".config/orbit-agent-bridge/token"))
WORKDIR = os.environ.get("ORBIT_WORKDIR", str(pathlib.Path.home()))
STATUS_FILE = STATE_DIR / "state.txt"
MODEL_FILE = STATE_DIR / "whisper_model.txt"
OWNER_FILE = STATE_DIR / "owner.txt"

ALLOWED_WHISPER_MODELS = ("base", "small", "medium")
DEFAULT_WHISPER_MODEL = os.environ.get("ORBIT_WHISPER_MODEL", "small").strip()

_TOKEN_RE = re.compile(r"bot[0-9]+:[A-Za-z0-9_-]+")
_whisper_state: dict[str, object] = {"name": None, "model": None}


def redact(text: str) -> str:
    return _TOKEN_RE.sub("bot[REDACTED]", str(text))


def get_whisper_model_name() -> str:
    if MODEL_FILE.exists():
        saved = MODEL_FILE.read_text(encoding="utf8").strip()
        if saved in ALLOWED_WHISPER_MODELS:
            return saved
    return DEFAULT_WHISPER_MODEL if DEFAULT_WHISPER_MODEL in ALLOWED_WHISPER_MODELS else "small"


def set_whisper_model_name(name: str) -> None:
    MODEL_FILE.write_text(name + "\n", encoding="utf8")
    if _whisper_state["name"] != name:
        _whisper_state["name"] = None
        _whisper_state["model"] = None


def load_whisper():
    from faster_whisper import WhisperModel

    name = get_whisper_model_name()
    if _whisper_state["name"] != name or _whisper_state["model"] is None:
        print(f"Загружаю Whisper ({name})...", flush=True)
        _whisper_state["model"] = WhisperModel(name, device="cpu", compute_type="int8")
        _whisper_state["name"] = name
        print(f"Whisper ({name}) готов.", flush=True)
    return _whisper_state["model"]


def recognize(data: bytes) -> str:
    segments, _ = load_whisper().transcribe(io.BytesIO(data), language="ru", vad_filter=True)
    return " ".join(x.text.strip() for x in segments).strip()


def status(value: str) -> None:
    try:
        STATUS_FILE.write_text(value, encoding="utf8")
    except OSError:
        pass


def load_token() -> str:
    token = os.environ.get("ORBIT_BOT_TOKEN", "").strip()
    if not token:
        try:
            token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            token = ""
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{25,}", token):
        print(f"Положи токен бота в {TOKEN_FILE} (права 600) или в ORBIT_BOT_TOKEN.")
        status("no token")
        sys.exit(2)
    return token


def allowed(m: dict, owner: int | None) -> bool:
    return bool(
        owner
        and m.get("chat", {}).get("type") == "private"
        and m["chat"]["id"] == owner == m.get("from", {}).get("id")
    )


def split_chunks(text: str, limit: int = 4000) -> list[str]:
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 3:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


class TypingIndicator:
    def __init__(self, api_fn, chat_id: int) -> None:
        self._api = api_fn
        self._chat_id = chat_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._api("sendChatAction", chat_id=self._chat_id, action="typing")
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(4.0)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._stop.set()


def build_menu_text(brain: OrbitBrain) -> str:
    cid = brain.get_main_cid()
    cid_short = (cid[:8] + "…") if cid else "создастся при сообщении"
    return (
        "🛰 Пульт управления «Орбита»\n"
        f"• Главный чат: {cid_short}\n"
        f"• Мозг: {brain.get_mode()} | Голос: {get_whisper_model_name()}\n"
        "• Автообновление MEMORY.md: ежедневно в 23:00\n\n"
        "Выбери действие кнопкой ниже (или просто напиши/надиктуй сообщение):"
    )


def build_menu_markup(brain: OrbitBrain, confirm_new: bool = False) -> dict:
    mode = brain.get_mode()
    w = get_whisper_model_name()

    def mark(label: str, active: bool) -> str:
        return f"✓ {label}" if active else label

    rows = [
        [
            {"text": "📊 Статус", "callback_data": "act:status"},
            {"text": "🩺 Диагностика", "callback_data": "act:heal"},
        ],
        [
            {"text": mark("🧠 Auto", mode == "auto"), "callback_data": "brain:auto"},
            {"text": mark("🤖 AGY", mode == "agy"), "callback_data": "brain:agy"},
            {"text": mark("⚡ DeepSeek", mode == "deepseek"), "callback_data": "brain:deepseek"},
        ],
        [
            {"text": "⚡ Пульс проектов", "callback_data": "act:pulse"},
            {"text": mark("🤖 Мозг: Codex", mode == "codex"), "callback_data": "brain:codex"},
        ],
        [
            {"text": "💾 Обновить память", "callback_data": "act:remember"},
            {"text": "📖 Читать MEMORY", "callback_data": "act:show_mem"},
        ],
        [
            {"text": "🔄 Рестарт agy-server", "callback_data": "act:restart_agy"},
            {"text": f"🎙 Голос: {w}", "callback_data": "act:cycle_whisper"},
        ],
    ]
    if confirm_new:
        rows.append([
            {"text": "⚠️ Сохранить память и освежить", "callback_data": "act:new_do"},
            {"text": "Отмена", "callback_data": "act:menu_refresh"},
        ])
    else:
        rows.append([
            {"text": "🧹 Освежить чат (с MEMORY)", "callback_data": "act:new_confirm"},
        ])
    return {"inline_keyboard": rows}


def format_status(brain: OrbitBrain) -> str:
    agy_ok = "да" if (shutil.which("agy") or (pathlib.Path.home() / ".local/bin/agy").exists()) else "нет"
    ds_ok = "да" if shutil.which("opencode") else "нет"
    cid = brain.get_main_cid() or "создастся на следующем сообщении"
    mem_mtime = (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(MEMORY_FILE.stat().st_mtime))
        if MEMORY_FILE.exists()
        else "нет файла"
    )
    return (
        "🛰 Орбита на связи.\n"
        f"• Главный чат: {cid}\n"
        f"• Режим мозга: {brain.get_mode()} (auto = Antigravity → резерв DeepSeek 1214)\n"
        f"• Antigravity: {agy_ok} | DeepSeek (OpenCode): {ds_ok}\n"
        f"• Whisper: {get_whisper_model_name()}\n"
        f"• MEMORY.md обновлён: {mem_mtime} (автосинк в 23:00)"
    )


def run() -> None:
    status("waiting")
    token = load_token()
    base = "https://api.telegram.org/"
    http = requests.Session()

    def api(method: str, timeout: float = 45, **kw):
        res = http.post(base + "bot" + token + "/" + method, json=kw, timeout=timeout).json()
        if not res.get("ok"):
            raise RuntimeError(f"{method}: {res.get('description', 'error')}")
        return res["result"]

    status("checking")
    me = api("getMe")
    print(f"Подключён @{me['username']} ({me['id']}).", flush=True)

    try:
        api(
            "setMyCommands",
            commands=[
                {"command": "menu", "description": "Пульт управления с кнопками"},
                {"command": "pulse", "description": "Пульс проектов за 24 ч или /pulse 48"},
                {"command": "status", "description": "Статус главного чата и мозгов"},
                {"command": "heal", "description": "Диагностика ПК, сервисов и сайтов"},
                {"command": "remember", "description": "Обновить вечную память (или /remember факт)"},
                {"command": "brain", "description": "Режим мозга: auto, agy, deepseek или codex"},
                {"command": "whisper", "description": "Модель голоса: base, small или medium"},
                {"command": "new", "description": "Сохранить память и освежить главный чат"},
            ],
        )
    except Exception as exc:  # noqa: BLE001
        print("setMyCommands пропущен:", redact(exc), flush=True)

    owner: int | None = None
    if os.getenv("ORBIT_OWNER_ID"):
        owner = int(os.environ["ORBIT_OWNER_ID"])
        if owner <= 0:
            raise ValueError("Invalid ORBIT_OWNER_ID")
    elif OWNER_FILE.exists():
        try:
            owner = int(OWNER_FILE.read_text().strip())
        except ValueError:
            owner = None
    status("linked" if owner else "waiting for start")

    code = secrets.token_hex(8)
    if not owner:
        print(f"Открой https://t.me/{me['username']} и отправь боту:", flush=True)
        print(f"/start {code}", flush=True)

    brain = OrbitBrain(cwd=WORKDIR)

    def send(text: str, reply_markup: dict | None = None) -> None:
        if not owner:
            return
        chunks = split_chunks(text)
        for i, chunk in enumerate(chunks):
            kw: dict = {"chat_id": owner, "text": chunk}
            if reply_markup and i == len(chunks) - 1:
                kw["reply_markup"] = reply_markup
            api("sendMessage", **kw)

    pulse_lock = threading.Lock()

    def pulse_worker(hours: int) -> None:
        try:
            try:
                result = subprocess.run(
                    [os.environ.get("ORBIT_PULSE_BIN") or str(pathlib.Path(WORKDIR).resolve() / "bin/orbit-pulse"), "--hours", str(hours)],
                    cwd=WORKDIR, capture_output=True, encoding="utf-8", errors="replace", timeout=180,
                )
                if result.returncode and not result.stdout.strip():
                    report = f"orbit-pulse завершился с кодом {result.returncode}."
                else:
                    report = result.stdout.strip() or "Пульс не вернул данных."
            except subprocess.TimeoutExpired:
                report = "Пульс не собрался за 180 секунд."
            except OSError as exc:
                report = f"Проверь ORBIT_PULSE_BIN: {exc.strerror}"
            send(report)
        except Exception as exc:
            print("Ошибка пульса:", redact(exc), flush=True)
        finally:
            pulse_lock.release()

    def start_pulse(hours: int = 24) -> None:
        if not pulse_lock.acquire(blocking=False):
            send("Пульс уже собирается.")
            return
        try:
            send("Собираю пульс...")
            threading.Thread(target=pulse_worker, args=(hours,), daemon=True).start()
        except Exception:
            pulse_lock.release()
            raise

    def send_menu() -> None:
        send(build_menu_text(brain), reply_markup=build_menu_markup(brain))

    def edit_menu(msg_id: int, confirm_new: bool = False) -> None:
        if not owner:
            return
        try:
            api(
                "editMessageText",
                chat_id=owner,
                message_id=msg_id,
                text=build_menu_text(brain),
                reply_markup=build_menu_markup(brain, confirm_new=confirm_new),
            )
        except Exception:  # noqa: BLE001
            pass

    def handle_callback(cb: dict) -> None:
        cb_id = cb.get("id")
        uid = (cb.get("from") or {}).get("id")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        msg_id = msg.get("message_id")
        data = (cb.get("data") or "").strip()

        if not owner or uid != owner or chat_id != owner:
            if cb_id:
                try:
                    api("answerCallbackQuery", callback_query_id=cb_id)
                except Exception:  # noqa: BLE001
                    pass
            return

        def ack(text: str = "") -> None:
            if cb_id:
                try:
                    api("answerCallbackQuery", callback_query_id=cb_id, text=text)
                except Exception:  # noqa: BLE001
                    pass

        if data.startswith("brain:"):
            choice = data.split(":", 1)[1]
            if choice in ALLOWED_MODES:
                brain.set_mode(choice)
                ack(f"Мозг: {choice}")
                if msg_id:
                    edit_menu(msg_id)
            else:
                ack("Неизвестный режим")
            return

        if data == "act:pulse":
            ack()
            start_pulse()
            return

        if data == "act:status":
            ack()
            send(format_status(brain))
            return

        if data == "act:heal":
            ack("Проверяю...")
            with TypingIndicator(api, owner):
                send(run_healthcheck(restart_server=False))
            return

        if data == "act:restart_agy":
            ack("Перезапускаю agy-server...")
            with TypingIndicator(api, owner):
                send(run_healthcheck(restart_server=True))
            return

        if data == "act:remember":
            ack("Обновляю MEMORY.md...")
            with TypingIndicator(api, owner):
                try:
                    res = sync_memory()
                    send(f"💾 Память (DeepSeek 1214):\n{res}")
                except Exception as exc:  # noqa: BLE001
                    send(f"Не удалось обновить память: {exc}")
            return

        if data == "act:show_mem":
            ack()
            if MEMORY_FILE.exists():
                send(MEMORY_FILE.read_text(encoding="utf-8"))
            else:
                send("Файл MEMORY.md пока не создан.")
            return

        if data == "act:cycle_whisper":
            cur = get_whisper_model_name()
            idx = (ALLOWED_WHISPER_MODELS.index(cur) + 1) % len(ALLOWED_WHISPER_MODELS)
            nxt = ALLOWED_WHISPER_MODELS[idx]
            set_whisper_model_name(nxt)
            ack(f"Whisper: {nxt}")
            if msg_id:
                edit_menu(msg_id)
            return

        if data == "act:new_confirm":
            ack()
            if msg_id:
                edit_menu(msg_id, confirm_new=True)
            return

        if data == "act:menu_refresh":
            ack()
            if msg_id:
                edit_menu(msg_id, confirm_new=False)
            return

        if data == "act:new_do":
            ack("Сохраняю память и освежаю чат...")
            if msg_id:
                edit_menu(msg_id, confirm_new=False)
            with TypingIndicator(api, owner):
                try:
                    mem_summary = sync_memory()
                except Exception as exc:  # noqa: BLE001
                    mem_summary = f"(автосохранение не сработало: {exc})"
                brain.reset_chat()
            send(
                f"💾 Перед сбросом:\n{mem_summary}\n\n"
                "🧹 Главный чат освежён. На следующем сообщении создастся чистый чат и подгрузит актуальный MEMORY.md."
            )
            return

        ack()

    offset = 0
    while True:
        try:
            updates = api("getUpdates", timeout=35, offset=offset, allowed_updates=["message", "callback_query"])
        except Exception as exc:  # noqa: BLE001
            print("Сбой getUpdates:", type(exc).__name__, redact(exc), flush=True)
            time.sleep(4)
            continue

        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "callback_query" in update:
                    handle_callback(update["callback_query"])
                    continue

                m = update.get("message") or {}
                text = (m.get("text") or m.get("caption") or "").strip()
                uid = (m.get("from") or {}).get("id")

                if not owner and allowed(m, uid) and text == "/start " + code:
                    owner = uid
                    OWNER_FILE.write_text(str(uid))
                    status("linked")
                    print("Привязка завершена.", flush=True)
                    send("Аккаунт привязан. Пиши или кидай голосовые — я сразу на связи.")
                    send_menu()
                    continue

                if not allowed(m, owner) or time.time() - m.get("date", 0) > 600:
                    continue

                if text in ("/start", "/menu"):
                    send_menu()
                    continue

                if text.split(maxsplit=1)[:1] == ["/pulse"]:
                    parts = text.split()
                    if len(parts) == 1:
                        start_pulse()
                    elif len(parts) == 2 and re.fullmatch(r"[1-9][0-9]{0,8}", parts[1]):
                        start_pulse(int(parts[1]))
                    else:
                        send("Укажи число часов, например /pulse 48.")
                    continue

                if text == "/status":
                    send(format_status(brain))
                    continue

                if text.startswith("/brain"):
                    parts = text.split()
                    if len(parts) == 1:
                        send_menu()
                    else:
                        choice = parts[1].lower()
                        if choice not in ALLOWED_MODES:
                            send(f"Неизвестный режим. Выбери: {', '.join(ALLOWED_MODES)}")
                        else:
                            brain.set_mode(choice)
                            send(f"Режим мозга переключён на: {choice}.")
                    continue

                if text.startswith("/heal"):
                    restart = "restart" in text.lower().split()[1:]
                    with TypingIndicator(api, owner):
                        report = run_healthcheck(restart_server=restart)
                    send(report)
                    continue

                if text.startswith("/remember"):
                    note = text[len("/remember"):].strip() or None
                    with TypingIndicator(api, owner):
                        try:
                            res = sync_memory(explicit_note=note)
                            send(f"💾 Память (DeepSeek 1214):\n{res}")
                        except Exception as exc:  # noqa: BLE001
                            send(f"Не удалось обновить память: {exc}")
                    continue

                if text == "/new":
                    with TypingIndicator(api, owner):
                        try:
                            mem_summary = sync_memory()
                        except Exception as exc:  # noqa: BLE001
                            mem_summary = f"(автосохранение не сработало: {exc})"
                        brain.reset_chat()
                    send(
                        f"💾 Перед сбросом:\n{mem_summary}\n\n"
                        "🧹 Главный чат освежён. На следующем сообщении создастся чистый чат и подгрузит актуальный MEMORY.md."
                    )
                    continue

                if text.startswith("/whisper"):
                    parts = text.split()
                    if len(parts) == 1:
                        send(
                            f"Текущая модель Whisper: {get_whisper_model_name()}.\n"
                            f"Доступны: {', '.join(ALLOWED_WHISPER_MODELS)}.\n"
                            "Пример: /whisper medium"
                        )
                    else:
                        choice = parts[1].lower()
                        if choice not in ALLOWED_WHISPER_MODELS:
                            send(f"Неизвестная модель. Выбери одну из: {', '.join(ALLOWED_WHISPER_MODELS)}")
                        else:
                            set_whisper_model_name(choice)
                            send(f"Переключил Whisper на {choice}. Загрузится при следующем голосовом.")
                    continue

                if "voice" in m:
                    v = m["voice"]
                    if v.get("duration", 0) > 300 or v.get("file_size", 0) > 15_000_000:
                        send("Слишком длинное голосовое — давай до 5 минут и 15 МБ.")
                        continue
                    with TypingIndicator(api, owner):
                        info = api("getFile", file_id=v["file_id"])
                        r = http.get(base + "file/bot" + token + "/" + info["file_path"], timeout=60)
                        r.raise_for_status()
                        text = recognize(r.content)
                    if not text:
                        send("Не разобрал голосовое, попробуй ещё раз.")
                        continue
                    send(f"🎙 {text}")

                if not text:
                    send("Пока понимаю текст и голосовые сообщения.")
                    continue

                with TypingIndicator(api, owner):
                    try:
                        reply, _ = brain.ask(text)
                    except BrainError as exc:
                        reply = f"Не удалось получить ответ: {exc}\nНажми /menu → 🩺 Диагностика."
                    except Exception as exc:  # noqa: BLE001
                        reply = f"Неожиданная ошибка: {type(exc).__name__}: {exc}"
                send(reply)
            except Exception as exc:  # noqa: BLE001
                print("Ошибка обработки сообщения:", type(exc).__name__, redact(exc), flush=True)
                try:
                    if owner:
                        send("Не удалось обработать сообщение, попробуй ещё раз.")
                except Exception:  # noqa: BLE001
                    pass


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001
        status(type(exc).__name__)
        print("Ошибка запуска:", type(exc).__name__, redact(exc))
        sys.exit(1)
