"""Unified brain dispatcher for Orbit.

Routes turns into a single shared Antigravity conversation (shared with desktop
CLI via main_conversation_id) and automatically falls back to DeepSeek V4.1
Flash 1214 (via `opencode run --archived -m deepseek/deepseek-flash`) when
Antigravity is unavailable. Also keeps a rolling local chat log so both brains
stay in sync with MEMORY.md.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any

STATE_DIR = pathlib.Path(os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local/state")) / "orbit-agent-bridge"
STATE_DIR.mkdir(parents=True, exist_ok=True)

MAIN_CID_FILE = STATE_DIR / "main_conversation_id"
BRAIN_MODE_FILE = STATE_DIR / "brain_mode.txt"
RECENT_LOG_FILE = STATE_DIR / "recent_chat.jsonl"
PENDING_SYNC_FILE = STATE_DIR / "pending_agy_sync.jsonl"
OWNER_NAME = os.getenv("ORBIT_OWNER_NAME", "Пользователь")
BOT_NAME = os.getenv("ORBIT_BOT_NAME", "Orbit")
PROJECTS = os.getenv("ORBIT_PROJECTS", "рабочие проекты")
WORKDIR = pathlib.Path(os.getenv("ORBIT_WORKDIR", pathlib.Path.home()))
MEMORY_FILE = pathlib.Path(os.getenv("ORBIT_MEMORY_FILE", WORKDIR / "MEMORY.md"))

ALLOWED_MODES = ("auto", "agy", "deepseek", "codex")
DEEPSEEK_MODEL = "deepseek/deepseek-flash"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class BrainError(RuntimeError):
    pass


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def short_reason(err: str) -> str:
    low = err.lower()
    if "location" in low or "eligib" in low or "not supported" in low:
        return "регион/eligibility"
    if "quota" in low or "rate limit" in low or "429" in low or "capacity" in low:
        return "квота/лимит"
    if "timeout" in low or "timed out" in low:
        return "таймаут"
    if "not found" in low or "no such file" in low:
        return "CLI недоступен"
    if "auth" in low or "login" in low or "401" in low:
        return "авторизация"
    clean = " ".join(err.strip().splitlines())[:80]
    return clean or "сбой"


class OrbitBrain:
    def __init__(self, cwd: str, agy_timeout: float = 300.0, ds_timeout: float = 240.0) -> None:
        self.cwd = cwd
        self.agy_timeout = agy_timeout
        self.ds_timeout = ds_timeout
        self._lock = threading.Lock()

    def get_mode(self) -> str:
        if BRAIN_MODE_FILE.exists():
            val = BRAIN_MODE_FILE.read_text(encoding="utf-8").strip().lower()
            if val in ALLOWED_MODES:
                return val
        return "auto"

    def set_mode(self, mode: str) -> str:
        mode = mode.strip().lower()
        if mode not in ALLOWED_MODES:
            raise ValueError(f"Unknown mode: {mode}")
        BRAIN_MODE_FILE.write_text(mode + "\n", encoding="utf-8")
        return mode

    def get_main_cid(self) -> str | None:
        if MAIN_CID_FILE.exists():
            val = MAIN_CID_FILE.read_text(encoding="utf-8").strip()
            if val:
                return val
        return None

    def set_main_cid(self, cid: str | None) -> None:
        if cid:
            MAIN_CID_FILE.write_text(cid.strip() + "\n", encoding="utf-8")
        elif MAIN_CID_FILE.exists():
            MAIN_CID_FILE.unlink()

    def reset_chat(self) -> None:
        with self._lock:
            self.set_main_cid(None)
            if PENDING_SYNC_FILE.exists():
                PENDING_SYNC_FILE.unlink()

    def _append_jsonl(self, path: pathlib.Path, entry: dict[str, Any], max_lines: int = 30) -> None:
        rows: list[str] = []
        if path.exists():
            rows = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        rows.append(json.dumps(entry, ensure_ascii=False))
        rows = rows[-max_lines:]
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def _read_recent(self, limit: int = 12) -> list[dict[str, Any]]:
        if not RECENT_LOG_FILE.exists():
            return []
        lines = [ln for ln in RECENT_LOG_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
        out: list[dict[str, Any]] = []
        for ln in lines[-limit:]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    def _pop_pending_sync(self) -> list[dict[str, Any]]:
        if not PENDING_SYNC_FILE.exists():
            return []
        lines = [ln for ln in PENDING_SYNC_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
        out: list[dict[str, Any]] = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    def _clear_pending_sync(self) -> None:
        if PENDING_SYNC_FILE.exists():
            PENDING_SYNC_FILE.unlink()

    def _format_recent_context(self, rows: list[dict[str, Any]], max_chars: int = 4500) -> str:
        if not rows:
            return "(история пуста)"
        parts: list[str] = []
        for r in rows:
            ts = r.get("ts", "")
            brain = r.get("brain", "?")
            u = (r.get("user") or "").strip()[:500]
            a = (r.get("reply") or "").strip()[:800]
            parts.append(f"[{ts}] {OWNER_NAME}: {u}\n[{brain}]: {a}")
        joined = "\n\n".join(parts)
        return joined[-max_chars:]

    def _run_agy(self, user_text: str) -> str:
        exe = shutil.which("agy") or str(pathlib.Path.home() / ".local/bin/agy")
        if not os.path.exists(exe):
            raise BrainError("agy binary not found")

        cid = self.get_main_cid()
        pending = self._pop_pending_sync()

        prefix_parts: list[str] = []
        if not cid:
            prefix_parts.append(
                f"Это новый главный чат «Орбита — Главный» (общий для ПК и Telegram {BOT_NAME}). "
                f"Сначала опирайся на вечную память {MEMORY_FILE}."
            )
        if pending:
            digest = self._format_recent_context(pending, max_chars=2500)
            prefix_parts.append(
                "Синхронизация контекста: пока ты был недоступен, на последние сообщения в Telegram "
                f"отвечали другие модели:\n{digest}"
            )

        prompt = f"[Telegram {BOT_NAME}] {user_text}"
        if prefix_parts:
            prompt = "\n\n".join(prefix_parts) + "\n\n" + prompt

        cmd = [exe, "--output-format", "json", "--dangerously-skip-permissions"]
        if cid:
            cmd += ["-r", cid]
        cmd += ["-p", prompt]

        env = dict(os.environ)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
        env["PATH"] = f"{pathlib.Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:{env.get('PATH', '')}"

        try:
            proc = subprocess.run(
                cmd,
                cwd=self.cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=self.agy_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise BrainError(f"timeout ({int(self.agy_timeout)}s)") from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()

        parsed: dict[str, Any] | None = None
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and ("response" in obj or "status" in obj or "conversation_id" in obj):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue

        if parsed:
            new_cid = parsed.get("conversation_id") or parsed.get("session_id")
            if new_cid and not cid:
                self.set_main_cid(str(new_cid))
            status = str(parsed.get("status", "")).upper()
            resp = (parsed.get("response") or "").strip()
            if status == "SUCCESS" and resp:
                self._clear_pending_sync()
                return resp
            err_msg = parsed.get("error") or resp or stderr or f"status={status or proc.returncode}"
            raise BrainError(str(err_msg))

        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise BrainError(detail[:300])

    def _run_codex(self, user_text: str) -> str:
        try:
            memory = MEMORY_FILE.read_text(encoding="utf-8") if MEMORY_FILE.exists() else ""
            if len(memory) > 4000:
                memory = memory[:1500] + "\n…\n" + memory[-2500:]
            prompt = (
                f"Ответь владельцу {BOT_NAME} кратко на русском. Не раскрывай секреты.\n"
                f"Справка из MEMORY.md:\n{memory}\n"
                f"Недавний диалог:\n{self._format_recent_context(self._read_recent(4))}\n"
                f"Текущее сообщение владельца:\n{user_text}"
            )
            with tempfile.TemporaryDirectory() as tmp:
                output = pathlib.Path(tmp) / "reply.txt"
                proc = subprocess.run(
                    ["codex", "exec", "--ephemeral", "--skip-git-repo-check",
                     "-s", "workspace-write", "-C", self.cwd, "--output-last-message", str(output), "-"],
                    cwd=self.cwd, input=prompt, encoding="utf-8", timeout=300,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                if proc.returncode:
                    raise BrainError(f"Codex завершился с кодом {proc.returncode}")
                answer = strip_ansi(output.read_text(encoding="utf-8")).strip() if output.exists() else ""
                if not answer:
                    raise BrainError("Codex вернул пустой ответ")
                return answer
        except subprocess.TimeoutExpired as exc:
            raise BrainError("Codex не ответил за 300 секунд") from exc
        except OSError as exc:
            raise BrainError(f"Ошибка Codex: {exc.strerror}") from exc

    def _run_deepseek(self, user_text: str, fallback_reason: str | None = None) -> str:
        exe = shutil.which("opencode") or "/usr/bin/opencode"
        if not os.path.exists(exe):
            raise BrainError("opencode binary not found")

        recent = self._format_recent_context(self._read_recent(limit=10))
        reason_line = (
            f"Ты сейчас работаешь как резервный мозг (Antigravity временно недоступен: {fallback_reason})."
            if fallback_reason
            else "Ты сейчас выбран владельцем вручную как активный мозг."
        )

        prompt = (
            f"Ты — личный ассистент «Орбита» (модель DeepSeek V4.1 Flash 1214), общаешься с владельцем {OWNER_NAME} "
            f"в Telegram-боте {BOT_NAME}. {reason_line}\n"
            f"Обязательно используй вечную память проекта и ПК в файле {MEMORY_FILE} (прочитай его при необходимости). "
            f"У тебя есть доступ к терминалу и файлам ПК в {self.cwd}: ты можешь проверять и чинить сервисы "
            f"(включая `systemctl --user status/restart agy-server.service`, проекты: {PROJECTS}), "
            f"обновлять {MEMORY_FILE} после значимых изменений. Не обходи региональные/авторизационные ограничения "
            f"и не выводи пароли/токены. Отвечай на русском языке, кратко, живо и по делу.\n\n"
            f"Последние сообщения диалога:\n{recent}\n\n"
            f"Новое сообщение от {OWNER_NAME}:\n{user_text}"
        )

        env = dict(os.environ)
        env["NO_COLOR"] = "1"
        env["PATH"] = f"{pathlib.Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:{env.get('PATH', '')}"

        try:
            proc = subprocess.run(
                [exe, "run", "--archived", "-m", DEEPSEEK_MODEL, prompt],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=self.ds_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise BrainError(f"deepseek timeout ({int(self.ds_timeout)}s)") from exc

        raw = strip_ansi(proc.stdout or "").strip()
        if proc.returncode != 0 and not raw:
            err = strip_ansi(proc.stderr or "").strip()
            raise BrainError(err[:300] or f"opencode exit {proc.returncode}")

        # OpenCode CLI sometimes prints tool/banner lines prefixed with `> ` / `$ ` / `→ ` / `← `.
        # Keep the clean assistant reply paragraphs at the end when tool logs precede them.
        cleaned_lines: list[str] = []
        for ln in raw.splitlines():
            s = ln.strip()
            if s.startswith(("> build ·", "→ Read ", "← Write ", "← Edit ", "$ ")):
                cleaned_lines = []
                continue
            cleaned_lines.append(ln)
        answer = "\n".join(cleaned_lines).strip() or raw
        if not answer:
            raise BrainError("DeepSeek вернул пустой ответ")
        return answer

    def ask(self, user_text: str) -> tuple[str, str]:
        """Returns (reply_text, brain_used)."""
        with self._lock:
            mode = self.get_mode()
            ts = time.strftime("%Y-%m-%d %H:%M")

            if mode in ("codex", "deepseek"):
                reply = self._run_codex(user_text) if mode == "codex" else self._run_deepseek(user_text)
                entry = {"ts": ts, "brain": mode, "user": user_text, "reply": reply}
                self._append_jsonl(RECENT_LOG_FILE, entry)
                self._append_jsonl(PENDING_SYNC_FILE, entry, max_lines=10)
                if mode == "codex":
                    return reply, mode
                return f"⚡ [DeepSeek 1214]\n\n{reply}", "deepseek"

            if mode == "agy":
                reply = self._run_agy(user_text)
                self._append_jsonl(RECENT_LOG_FILE, {"ts": ts, "brain": "agy", "user": user_text, "reply": reply})
                return reply, "agy"

            # mode == "auto"
            try:
                reply = self._run_agy(user_text)
                self._append_jsonl(RECENT_LOG_FILE, {"ts": ts, "brain": "agy", "user": user_text, "reply": reply})
                return reply, "agy"
            except BrainError as agy_err:
                reason = short_reason(str(agy_err))
                try:
                    reply = self._run_deepseek(user_text, fallback_reason=reason)
                    entry = {"ts": ts, "brain": "deepseek", "user": user_text, "reply": reply}
                    self._append_jsonl(RECENT_LOG_FILE, entry)
                    self._append_jsonl(PENDING_SYNC_FILE, entry, max_lines=10)
                    return f"⚡ [Резерв: DeepSeek 1214 | Antigravity: {reason}]\n\n{reply}", "deepseek"
                except BrainError as ds_err:
                    raise BrainError(f"Antigravity ({reason}) и DeepSeek ({short_reason(str(ds_err))}) недоступны") from ds_err


def _cmd_out(cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or p.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


def run_healthcheck(restart_server: bool = False) -> str:
    lines: list[str] = ["🩺 Диагностика Орбиты"]
    if restart_server:
        rc, out = _cmd_out(["systemctl", "--user", "restart", "agy-server.service"], timeout=15)
        time.sleep(2)
        lines.append(f"• Перезапуск agy-server: {'OK' if rc == 0 else out}")

    for unit in ("agy-server.service", "orbit-agent.service"):
        rc, out = _cmd_out(["systemctl", "--user", "is-active", unit], timeout=3)
        icon = "✅" if out == "active" else "❌"
        lines.append(f"• {unit}: {icon} {out}")

    rc_happ, _ = _cmd_out(["pgrep", "-x", "Happ"], timeout=3)
    lines.append(f"• Happ: {'✅ запущен' if rc_happ == 0 else '⚠️ не запущен'}")

    agy_exe = shutil.which("agy") or str(pathlib.Path.home() / ".local/bin/agy")
    rc_srv, out_srv = _cmd_out([agy_exe, "server", "status"], timeout=5)
    auth_line = next((l.strip() for l in out_srv.splitlines() if l.strip().startswith("Auth:")), "")
    lines.append(f"• agy server: {'✅ ' + (auth_line or 'running') if rc_srv == 0 else '❌ ' + short_reason(out_srv)}")

    for host in os.getenv("ORBIT_SSH_HOSTS", "").split():
        rc_ssh, _ = _cmd_out(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host, "true"], timeout=6)
        lines.append(f"• ssh {host}: {'✅ OK' if rc_ssh == 0 else '❌ нет доступа'}")

    for url in os.getenv("ORBIT_HEALTH_URLS", "").split():
        rc_http, code = _cmd_out(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5", url], timeout=7)
        ok = rc_http == 0 and code.startswith(("2", "3"))
        lines.append(f"• {url}: {'✅ HTTP ' + code if ok else '❌ ' + (code or 'ошибка')}")

    rc_df, df_out = _cmd_out(["df", "-h", "--output=avail,pcent", "/"], timeout=3)
    if rc_df == 0 and len(df_out.splitlines()) >= 2:
        avail, pcent = df_out.splitlines()[1].split()
        lines.append(f"• Диск /: свободно {avail} (занято {pcent})")

    cid = MAIN_CID_FILE.read_text(encoding="utf-8").strip() if MAIN_CID_FILE.exists() else "не задан"
    mode = BRAIN_MODE_FILE.read_text(encoding="utf-8").strip() if BRAIN_MODE_FILE.exists() else "auto"
    lines.append(f"• Главный чат: {cid[:8]}… | Мозг: {mode}")
    return "\n".join(lines)
