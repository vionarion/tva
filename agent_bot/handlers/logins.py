"""Sign-in commands for the subscription harnesses: DeepSeek, Grok, Kimi."""

import asyncio
import logging
import os
import re
import time
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

log = logging.getLogger(__name__)


class LoginsMixin:
    async def cmd_deepseek_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        binary = self.agent.deepseek_harness_cli()
        if not binary:
            await update.message.reply_text("DeepSeek Harness пока не установлен на сервере.")
            return
        existing = self.deepseek_login_procs.get(chat_id)
        if existing and existing.returncode is None:
            await update.message.reply_text("Вход уже запущен. Закончи авторизацию или используй /deepseek_login_done.")
            return

        env = {
            "HOME": str(Path.home()),
            "PATH": f"{Path(binary).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
            "USER": os.environ.get("USER", "claude"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TERM": "dumb",
            "DSH_HOME": str(self.agent.deepseek_harness_home()),
        }
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                binary, "--profile", "web", "--no-open", "--port", "3091",
                cwd=str(self.config.workspace_dir), env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            deadline = time.monotonic() + 25
            login_url = None
            while time.monotonic() < deadline:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=max(0.1, deadline - time.monotonic())
                )
                if not line:
                    break
                match = re.search(rb"https?://127\.0\.0\.1:3091/\?token=[A-Za-z0-9_-]+", line)
                if match:
                    login_url = match.group(0).decode("ascii")
                    break
            if not login_url:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                await update.message.reply_text("Не удалось запустить окно входа. Попробуй /deepseek_login ещё раз позже.")
                return

            self.deepseek_login_procs[chat_id] = proc
            self.deepseek_login_timeouts[chat_id] = asyncio.create_task(
                self._expire_deepseek_login(chat_id, proc)
            )
            await update.message.reply_text(
                "Окно входа открыто на 15 минут. На компьютере создай SSH-туннель к серверу "
                "(подставь свой обычный адрес подключения):\n"
                "ssh -L 3091:127.0.0.1:3091 <адрес сервера>\n\n"
                "Пока туннель подключён, открой в браузере эту личную ссылку и войди в аккаунт DeepSeek:\n"
                f"{login_url}\n\n"
                "После успешного входа напиши /deepseek_login_done. Ссылку никому не пересылай."
            )
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            await update.message.reply_text("Окно входа не запустилось вовремя. Попробуй ещё раз позже.")
        except Exception as exc:
            log.warning("DeepSeek Harness login did not start (%s)", type(exc).__name__)
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            await update.message.reply_text("Не удалось запустить вход DeepSeek. Попробуй позже.")

    async def _expire_deepseek_login(
        self, chat_id: int, proc: asyncio.subprocess.Process,
    ) -> None:
        await asyncio.sleep(900)
        if self.deepseek_login_procs.get(chat_id) is not proc:
            return
        await self._stop_deepseek_login(chat_id)
        try:
            await self.application.bot.send_message(chat_id, "Окно входа DeepSeek закрыто по таймеру.")
        except Exception:
            log.info("Could not send DeepSeek login timeout notice")

    async def _stop_deepseek_login(self, chat_id: int) -> None:
        task = self.deepseek_login_timeouts.pop(chat_id, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        proc = self.deepseek_login_procs.pop(chat_id, None)
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def cmd_deepseek_login_done(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        if chat_id not in self.deepseek_login_procs:
            await update.message.reply_text("Окно входа сейчас не запущено.")
            return
        await self._stop_deepseek_login(chat_id)
        self._login_marker("deepseek_harness").touch()
        await update.message.reply_text("Окно закрыто, DeepSeek Harness уже выбран.")

    async def cmd_grok_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        binary = self.agent.grok_cli()
        if not binary:
            await update.message.reply_text("Grok Build пока не установлен на сервере.")
            return
        if chat_id in self.grok_login_chats:
            await update.message.reply_text("Вход Grok уже запущен; проверь предыдущее сообщение со ссылкой.")
            return

        self.grok_login_chats.add(chat_id)
        proc = None
        try:
            env = {
                "HOME": str(Path.home()),
                "PATH": f"{Path(binary).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
                "USER": os.environ.get("USER", "claude"),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "TERM": "dumb",
            }
            proc = await asyncio.create_subprocess_exec(
                binary, "login", "--device-auth",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            url = None
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not url:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line.decode(errors="replace"))
                candidate = re.search(r"https://[^\s<>\"']+", text)
                if candidate:
                    from urllib.parse import urlsplit
                    parts = urlsplit(candidate.group(0).rstrip(".,)"))
                    host = parts.hostname or ""
                    if host == "x.ai" or host.endswith((".x.ai", ".grok.com")) or host == "grok.com":
                        url = parts.geturl()

            if not url:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                await update.message.reply_text("Не удалось получить ссылку для входа Grok. Попробуй /grok_login ещё раз чуть позже.")
                return

            await update.message.reply_text(
                f"Открой ссылку, войди в свой аккаунт X/Grok и подтверди код (он уже в ссылке):\n{url}\n\nПосле подтверждения я сообщу, когда вход завершится."
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=600)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                await update.message.reply_text("Вход не завершён за 10 минут. Когда будешь готов, запусти /grok_login ещё раз.")
                return
            if proc.returncode == 0:
                self._login_marker("grok").touch()
                await update.message.reply_text("✅ Grok Build подключён по подписке и уже выбран.")
            else:
                await update.message.reply_text("Вход Grok не завершился. Можно повторить его командой /grok_login.")
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            raise
        except Exception as exc:
            log.warning("Grok subscription login did not complete (%s)", type(exc).__name__)
            await update.message.reply_text("Не удалось начать вход Grok. Попробуй /grok_login позже.")
        finally:
            self.grok_login_chats.discard(chat_id)

    async def cmd_kimi_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        binary = self.agent.kimi_cli()
        if not binary:
            await update.message.reply_text("Kimi Code пока не установлен на сервере.")
            return
        if chat_id in self.kimi_login_chats:
            await update.message.reply_text("Вход Kimi уже запущен; проверь предыдущее сообщение со ссылкой.")
            return

        self.kimi_login_chats.add(chat_id)
        proc = None
        try:
            await update.message.reply_text(
                "Запускаю вход Kimi Code по подписке, без API-ключа. Перед первым запросом отключи Extra Usage в аккаунте Kimi: если он включён, после исчерпания подписочной квоты могут списываться дополнительные деньги."
            )
            env = {
                "HOME": str(Path.home()),
                "PATH": f"{Path(binary).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
                "USER": os.environ.get("USER", "claude"),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "TERM": "dumb",
            }
            proc = await asyncio.create_subprocess_exec(
                binary, "login", "--region", "global",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            url = code = None
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                text = re.sub(r"\x1b\[[0-9;]*m", "", line.decode(errors="replace"))
                if not url:
                    candidate = re.search(r"https://[^\s<>\"']+", text)
                    if candidate:
                        from urllib.parse import parse_qs, urlsplit
                        parts = urlsplit(candidate.group(0).rstrip(".,)"))
                        host = parts.hostname or ""
                        if host in {"kimi.ai", "kimi.com"} or host.endswith((".kimi.ai", ".kimi.com")):
                            url = parts.geturl()
                            query_code = parse_qs(parts.query).get("user_code") or parse_qs(parts.query).get("code")
                            if query_code and re.fullmatch(r"[A-Z0-9-]{4,}", query_code[0], re.IGNORECASE):
                                code = query_code[0]
                if not code:
                    match = re.search(r"(?:user\s*code|verification\s*code|code)\s*[:：]\s*([A-Z0-9-]{4,})", text, re.IGNORECASE)
                    if match:
                        code = match.group(1)
                if url and code:
                    break

            if not url or not code:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                await update.message.reply_text("Не удалось получить ссылку для входа Kimi. Попробуй /kimi_login ещё раз чуть позже.")
                return

            await update.message.reply_text(
                f"Открой ссылку и введи одноразовый код, чтобы подтвердить вход в свой Kimi Code по подписке:\n{url}\nКод: {code}\n\nПосле подтверждения я сообщу, когда вход завершится."
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=600)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                await update.message.reply_text("Вход не завершён за 10 минут. Когда будешь готов, запусти /kimi_login ещё раз.")
                return
            if proc.returncode == 0:
                self._login_marker("kimi").touch()
                await update.message.reply_text("✅ Kimi Code подключён по подписке и уже выбран.")
            else:
                await update.message.reply_text("Вход Kimi не завершился. Можно повторить его командой /kimi_login.")
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            raise
        except Exception as exc:
            log.warning("Kimi subscription login did not complete (%s)", type(exc).__name__)
            await update.message.reply_text("Не удалось начать вход Kimi. Попробуй /kimi_login позже.")
        finally:
            self.kimi_login_chats.discard(chat_id)
            if proc and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
