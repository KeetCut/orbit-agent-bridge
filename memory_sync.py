#!/usr/bin/env python3
"""Automatic MEMORY.md updater powered by DeepSeek V4.1 Flash 1214.

Reads only new turns from the shared main Antigravity transcript and the local
Telegram recent_chat log since the last cursor, backs up MEMORY.md, and asks
DeepSeek V4.1 Flash 1214 (via OpenCode) to merge any genuinely important new
facts/decisions/completed tasks into MEMORY.md without storing secrets.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any

STATE_DIR = pathlib.Path(os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local/state")) / "orbit-agent-bridge"
STATE_DIR.mkdir(parents=True, exist_ok=True)

MAIN_CID_FILE = STATE_DIR / "main_conversation_id"
RECENT_LOG_FILE = STATE_DIR / "recent_chat.jsonl"
CURSOR_FILE = STATE_DIR / "memory_cursor.json"
BACKUP_DIR = STATE_DIR / "memory_backups"
OWNER_NAME = os.getenv("ORBIT_OWNER_NAME", "Пользователь")
PROJECTS = os.getenv("ORBIT_PROJECTS", "рабочие проекты")
WORKDIR = pathlib.Path(os.getenv("ORBIT_WORKDIR", pathlib.Path.home()))
MEMORY_FILE = pathlib.Path(os.getenv("ORBIT_MEMORY_FILE", WORKDIR / "MEMORY.md"))
BRAIN_ROOT = pathlib.Path.home() / ".gemini/antigravity-cli/brain"
DEEPSEEK_MODEL = "deepseek/deepseek-flash"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _load_cursor() -> dict[str, Any]:
    if CURSOR_FILE.exists():
        try:
            return json.loads(CURSOR_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_cursor(data: dict[str, Any]) -> None:
    CURSOR_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _backup_memory() -> pathlib.Path | None:
    if not MEMORY_FILE.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    dst = BACKUP_DIR / f"MEMORY-{ts}.md"
    shutil.copy2(MEMORY_FILE, dst)
    backups = sorted(BACKUP_DIR.glob("MEMORY-*.md"))
    for old in backups[:-20]:
        try:
            old.unlink()
        except OSError:
            pass
    return dst


def _collect_new_dialogue(cursor: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    items: list[str] = []
    new_cursor = dict(cursor)

    # 1. Main Antigravity conversation transcript
    cid = MAIN_CID_FILE.read_text(encoding="utf-8").strip() if MAIN_CID_FILE.exists() else ""
    if cid:
        tpath = BRAIN_ROOT / cid / ".system_generated/logs/transcript.jsonl"
        if tpath.exists():
            prev_cid = cursor.get("main_cid")
            last_step = int(cursor.get("main_last_step", -1)) if prev_cid == cid else -1
            max_step = last_step
            for raw in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                idx = obj.get("step_index")
                if not isinstance(idx, int) or idx <= last_step:
                    continue
                if idx > max_step:
                    max_step = idx
                t = obj.get("type")
                content = (obj.get("content") or "").strip()
                if not content:
                    continue
                if t == "USER_INPUT":
                    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                    req = (m.group(1) if m else content).strip()
                    if req:
                        items.append(f"[AGY #{idx}] {OWNER_NAME}: {req[:600]}")
                elif t == "PLANNER_RESPONSE":
                    items.append(f"[AGY #{idx}] Орбита: {content[:900]}")
            new_cursor["main_cid"] = cid
            new_cursor["main_last_step"] = max_step

    # 2. Local Telegram recent_chat.jsonl (captures DeepSeek fallback turns too)
    if RECENT_LOG_FILE.exists():
        last_ts = str(cursor.get("recent_last_ts", ""))
        max_ts = last_ts
        for raw in RECENT_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                r = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts = str(r.get("ts") or "")
            if ts and ts <= last_ts:
                continue
            if ts > max_ts:
                max_ts = ts
            if r.get("brain") == "deepseek":
                u = (r.get("user") or "").strip()[:500]
                a = (r.get("reply") or "").strip()[:700]
                items.append(f"[TG-DeepSeek {ts}] {OWNER_NAME}: {u}\nОтвет: {a}")
        new_cursor["recent_last_ts"] = max_ts

    return items, new_cursor


def sync_memory(explicit_note: str | None = None) -> str:
    cursor = _load_cursor()
    new_items, next_cursor = _collect_new_dialogue(cursor)
    note = (explicit_note or "").strip()

    if not new_items and not note:
        return "Новых событий с прошлого обновления нет — MEMORY.md уже актуален."

    exe = shutil.which("opencode") or "/usr/bin/opencode"
    if not os.path.exists(exe):
        raise RuntimeError("opencode не найден")

    _backup_memory()

    today = time.strftime("%Y-%m-%d")
    digest_block = "\n\n".join(new_items)[-12000:] if new_items else "(нет новых реплик)"
    explicit_block = f"\n\nЯвный факт от владельца (ОБЯЗАТЕЛЬНО сохранить в нужный раздел):\n{note}" if note else ""

    prompt = (
        f"Ты обновляешь файл вечной памяти {MEMORY_FILE} для владельца {OWNER_NAME}. Сегодня {today}.\n"
        f"1. Прочитай текущий {MEMORY_FILE}.\n"
        f"2. Изучи новые события ниже и оцени, есть ли среди них значимые изменения "
        f"(новые/закрытые задачи по проектам ({PROJECTS}), новые сервисы/настройки ПК, "
        f"изменения по людям/договорённостям/финансам, явные факты от владельца).\n"
        f"3. Если значимых изменений НЕТ (только болтовня или тесты связи), НЕ меняй файл и ответь: "
        f"«Значимых изменений нет, MEMORY.md без правок.»\n"
        f"4. Если изменения есть — аккуратно обнови {MEMORY_FILE}: сохрани компактную структуру, обнови дату "
        f"«Актуально на: {today}», убери устаревшее и добавь новое. НИКОГДА не записывай пароли, токены, API-ключи "
        f"и приватные платёжные реквизиты.\n"
        f"5. В конце ответь кратко по-русски (2–4 строки): что именно добавил/обновил в MEMORY.md.\n\n"
        f"Новые события:\n{digest_block}{explicit_block}"
    )

    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    env["PATH"] = f"{pathlib.Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:{env.get('PATH', '')}"

    proc = subprocess.run(
        [exe, "run", "--archived", "-m", DEEPSEEK_MODEL, prompt],
        cwd=str(pathlib.Path.home()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
    )

    raw = _ANSI_RE.sub("", proc.stdout or "").strip()
    if proc.returncode != 0 and not raw:
        err = _ANSI_RE.sub("", proc.stderr or "").strip()
        raise RuntimeError(err[:250] or f"opencode exit {proc.returncode}")

    cleaned: list[str] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith(("> build ·", "→ Read ", "← Write ", "← Edit ", "$ ")):
            cleaned = []
            continue
        cleaned.append(ln)
    summary = "\n".join(cleaned).strip() or raw or "MEMORY.md проверен."

    _save_cursor(next_cursor)
    return summary


if __name__ == "__main__":
    note_arg = " ".join(sys.argv[1:]).strip() or None
    print(sync_memory(explicit_note=note_arg))
