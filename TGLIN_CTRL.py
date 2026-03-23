import os
import asyncio
import subprocess
import tempfile
import webbrowser
from datetime import datetime
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ────────────────────────────────────────────────
# CONFIGURATION - შეცვალე ესენი !!!
# ────────────────────────────────────────────────
BOT_TOKEN = ""     # ← შეცვალე!
ALLOWED_USER_ID =            # შენი Telegram ID
SECRET_PASSWORD = ""
WORKING_DIR = ""   # სამუშაო დირექტორია

GALLERY_DIR = os.path.join(WORKING_DIR, "gallery")
os.makedirs(GALLERY_DIR, exist_ok=True)

TELEGRAM_MAX_LEN = 4000   # Telegram-ის ლიმიტი (4096 სიმბოლო)
MIC_CLIP_SECONDS = 10     # ყოველი კლიპის ხანგრძლივობა წამებში

# ────────────────────────────────────────────────
# გლობალური ცვლადები
# ────────────────────────────────────────────────
authorized = False
last_auth_time = None
terminal_active = False
terminal_cwd = WORKING_DIR
terminal_history = []
TERMINAL_HISTORY_MAX = 1000

mic_task = None

# ────────────────────────────────────────────────
# ავტორიზაციის შემოწმება
# ────────────────────────────────────────────────
def is_authorized() -> bool:
    global authorized, last_auth_time
    if not authorized:
        return False
    if (datetime.now() - last_auth_time).total_seconds() > 3600:  # 60 წუთი
        authorized = False
        return False
    return True

# ────────────────────────────────────────────────
# მიკროფონის წყაროს ავტო-აღმოჩენა (pactl)
# ────────────────────────────────────────────────
def _get_real_mic_source() -> str | None:
    """
    პირველ ხელმისაწვდომ input source-ს აბრუნებს PulseAudio-დან.
    თუ pactl არ არის დაინსტალირებული ან წყარო ვერ მოიძებნა — None.
    """
    try:
        result = subprocess.run(
            ["pactl", "list", "short", "sources"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.splitlines():
            # input source-ები ჩვეულებრივ შეიცავს "input" ან "monitor"-ს (monitor-ები ვერ ვიყენებთ)
            parts = line.split()
            if len(parts) >= 2:
                name = parts[1]
                if "monitor" not in name.lower():
                    return name
    except Exception:
        pass
    return None

# ────────────────────────────────────────────────
# მიკროფონის ჩაწერის ლუპი (ffmpeg, 10 წამიანი MP3-ები)
# ────────────────────────────────────────────────
async def mic_record_loop(chat_id: int, application: Application, source: str):
    """
    უსასრულოდ იწერს MIC_CLIP_SECONDS-წამიან MP3 კლიპებს
    და გზავნის Telegram-ზე. ipv ჩართვა: /mic start
    """
    clip_counter = 0
    while True:
        clip_counter += 1
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp_path = tmp.name

        try:
            # ffmpeg: PulseAudio source → MP3
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y",
                "-f", "pulse",
                "-i", source,
                "-t", str(MIC_CLIP_SECONDS),
                "-acodec", "libmp3lame",
                "-q:a", "4",
                tmp_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()

            if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
                ts = datetime.now().strftime("%H:%M:%S")
                caption = f"🎙️ კლიპი #{clip_counter} | {ts}"
                with open(tmp_path, "rb") as audio_file:
                    await application.bot.send_audio(
                        chat_id=chat_id,
                        audio=audio_file,
                        caption=caption,
                        title=f"mic_{clip_counter}",
                        performer="controller",
                    )
        except asyncio.CancelledError:
            break
        except Exception as e:
            try:
                await application.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚠️ მიკროფონის შეცდომა: {e}"
                )
            except Exception:
                pass
            await asyncio.sleep(3)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

# ────────────────────────────────────────────────
# ტერმინალის ბრძანების შესრულება (cd მხარდაჭერით)
# ────────────────────────────────────────────────
async def _run_command_in_session(cmd: str) -> str:
    global terminal_cwd

    # cd ბრძანების დამუშავება ხელით
    stripped = cmd.strip()
    if stripped == "cd" or stripped == "cd ~":
        new_dir = os.path.expanduser("~")
        terminal_cwd = new_dir
        return f"(გადავედი: {terminal_cwd})"
    if stripped.startswith("cd "):
        target = stripped[3:].strip()
        target = os.path.expanduser(target)
        if not os.path.isabs(target):
            target = os.path.join(terminal_cwd, target)
        target = os.path.normpath(target)
        if os.path.isdir(target):
            terminal_cwd = target
            return f"(გადავედი: {terminal_cwd})"
        else:
            return f"cd: {target}: No such file or directory"

    try:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=terminal_cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            return "⏱️ ბრძანება გაუქმდა (30 წამის ლიმიტი)"

        output = stdout.decode(errors="replace") + stderr.decode(errors="replace")
        return output.strip() or "(ცარიელი გამოტანა)"
    except Exception as e:
        return f"შეცდომა: {e}"


def _truncate(text: str, max_len: int = TELEGRAM_MAX_LEN) -> str:
    """Telegram-ის ლიმიტის დასაცავად."""
    if len(text) <= max_len:
        return text
    half = max_len // 2
    return text[:half] + "\n…[შეკვეცილია]…\n" + text[-half:]

# ────────────────────────────────────────────────
# ბრძანებები
# ────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_USER_ID:
        await update.message.reply_text("წვდომა აკრძალულია.")
        return

    if not context.args:
        await update.message.reply_text("/start <პაროლი>")
        return

    if context.args[0] == SECRET_PASSWORD:
        global authorized, last_auth_time
        authorized = True
        last_auth_time = datetime.now()
        await update.message.reply_text(
            "🔓 *წვდომა დაშვებულია!* (60 წუთი)\n\n"
            "შესაძლო ბრძანებები:\n"
            "• /terminal — ტერმინალი\n"
            "• /mic start | stop | status\n"
            "• /bluetooth\n"
            "• /url <ბმული>\n\n"
            "გინდა ახლავე ჩაიწეროს მიკროფონი? *კი* / *არა*",
            parse_mode="Markdown"
        )
        context.user_data["awaiting_mic_confirm"] = True
    else:
        await update.message.reply_text("❌ არასწორი პაროლი")


async def cmd_terminal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global terminal_active, terminal_cwd, terminal_history

    if update.effective_user.id != ALLOWED_USER_ID or not is_authorized():
        await update.message.reply_text("გამოიყენე /start <პაროლი> ჯერ")
        return

    args = context.args

    if args and args[0].lower() in ["close", "დახურვა"]:
        terminal_active = False
        terminal_cwd = WORKING_DIR
        await update.message.reply_text("🔴 ტერმინალი დახურულია")
        return

    if args and args[0].lower() == "help":
        await update.message.reply_text(
            "*ტერმინალის გამოყენება:*\n"
            "• `/terminal` — ინტერაქტიური რეჟიმი (შემდეგ პირდაპირ წერე)\n"
            "• `/terminal <ბრძანება>` — ერთჯერადი გაშვება\n"
            "• `/terminal close` — დახურვა\n"
            "• `cd`, `ls`, `pwd`, `git`, `python` — ყველა მხარდაჭერილია\n"
            "• `cd` ცვლის სამუშაო დირექტორიას სესიის განმავლობაში",
            parse_mode="Markdown"
        )
        return

    if not args:
        terminal_active = True
        await update.message.reply_text(
            f"🟢 *ტერმინალი გახსნილია*\n`{terminal_cwd}` $\n\n"
            "წერე ბრძანებები პირდაპირ. `/terminal close` — დახურვა.",
            parse_mode="Markdown"
        )
        return

    # ერთჯერადი ბრძანება
    command = " ".join(args)
    terminal_history.append(command)
    if len(terminal_history) > TERMINAL_HISTORY_MAX:
        terminal_history.pop(0)

    wait = await update.message.reply_text("⏳ ...")
    result = await _run_command_in_session(command)
    text = _truncate(f"`{terminal_cwd}` $ `{command}`\n\n{result}")
    await wait.edit_text(text, parse_mode="Markdown")


async def cmd_mic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global mic_task

    if update.effective_user.id != ALLOWED_USER_ID or not is_authorized():
        await update.message.reply_text("გამოიყენე /start <პაროლი> ჯერ")
        return

    if not context.args:
        await update.message.reply_text("გამოყენება: /mic start | stop | status")
        return

    action = context.args[0].lower()

    if action == "start":
        if mic_task and not mic_task.done():
            await update.message.reply_text("⚠️ უკვე მიმდინარეობს")
            return
        source = _get_real_mic_source()
        if not source:
            await update.message.reply_text(
                "❌ მიკროფონი ვერ მოიძებნა.\n"
                "დარწმუნდი რომ PulseAudio/PipeWire მუშაობს და ffmpeg დაინსტალირებულია."
            )
            return
        mic_task = asyncio.create_task(
            mic_record_loop(update.effective_chat.id, context.application, source)
        )
        await update.message.reply_text(f"🎙️ ჩაწერა დაიწყო\nwყarო: `{source}`", parse_mode="Markdown")

    elif action == "stop":
        if mic_task and not mic_task.done():
            mic_task.cancel()
            mic_task = None
            await update.message.reply_text("⏹️ ჩაწერა გაჩერდა")
        else:
            await update.message.reply_text("არაფერი მიმდინარეობს")

    elif action == "status":
        if mic_task and not mic_task.done():
            await update.message.reply_text("🎙️ მიკროფონი: *აქტიურია*", parse_mode="Markdown")
        else:
            await update.message.reply_text("⏹️ მიკროფონი: *გაჩერებულია*", parse_mode="Markdown")
    else:
        await update.message.reply_text("გამოყენება: /mic start | stop | status")


async def cmd_bluetooth(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_USER_ID or not is_authorized():
        await update.message.reply_text("გამოიყენე /start <პაროლი> ჯერ")
        return

    wait = await update.message.reply_text("🔵 Bluetooth-ის სკანირება...")
    try:
        proc = await asyncio.create_subprocess_exec(
            "bluetoothctl", "devices",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        output = stdout.decode(errors="replace").strip()
        if not output:
            output = "მოწყობილობები ვერ მოიძებნა (დარწმუნდი რომ Bluetooth ჩართულია)"
        await wait.edit_text(f"🔵 *Bluetooth მოწყობილობები:*\n\n{_truncate(output)}", parse_mode="Markdown")
    except asyncio.TimeoutError:
        await wait.edit_text("⏱️ Bluetooth სკანირება ვადაგავარდა")
    except FileNotFoundError:
        await wait.edit_text("❌ `bluetoothctl` ვერ მოიძებნა. დააინსტალირე: `sudo apt install bluez`")
    except Exception as e:
        await wait.edit_text(f"❌ შეცდომა: {e}")


async def cmd_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_USER_ID or not is_authorized():
        await update.message.reply_text("გამოიყენე /start <პაროლი> ჯერ")
        return

    if not context.args:
        await update.message.reply_text("გამოყენება: /url https://youtube.com/...")
        return

    url = context.args[0].strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    try:
        opened = webbrowser.open(url, new=2)
        if opened:
            await update.message.reply_text(f"🌐 გახსნილია ბრაუზერში:\n{url}")
        else:
            # webbrowser-ის fallback xdg-open-ზე
            proc = await asyncio.create_subprocess_exec(
                "xdg-open", url,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
            await update.message.reply_text(f"🌐 xdg-open გახსნილია:\n{url}")
    except Exception as e:
        await update.message.reply_text(f"❌ შეცდომა: {e}")

# ────────────────────────────────────────────────
# ფოტოების შენახვა gallery-ში
# ────────────────────────────────────────────────
async def handle_photos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_USER_ID or not is_authorized():
        return

    photo = update.message.photo[-1]  # ყველაზე დიდი ზომა
    file = await context.bot.get_file(photo.file_id)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"photo_{ts}.jpg"
    path = os.path.join(GALLERY_DIR, filename)

    await file.download_to_drive(path)
    size_kb = os.path.getsize(path) // 1024
    await update.message.reply_text(
        f"🖼️ ფოტო შენახულია:\n`gallery/{filename}` ({size_kb} KB)",
        parse_mode="Markdown"
    )

# ────────────────────────────────────────────────
# ნებისმიერი ტექსტური შეტყობინება (ტერმინალი + დადასტურება)
# ────────────────────────────────────────────────
async def any_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global mic_task

    if update.effective_user.id != ALLOWED_USER_ID:
        return

    text = update.message.text.strip()
    text_lower = text.lower()

    # მიკროფონის დადასტურება
    if context.user_data.get("awaiting_mic_confirm"):
        context.user_data["awaiting_mic_confirm"] = False
        if text_lower in ["კი", "დიახ", "კარგი", "yes", "ok"]:
            source = _get_real_mic_source()
            if source:
                mic_task = asyncio.create_task(
                    mic_record_loop(update.effective_chat.id, context.application, source)
                )
                await update.message.reply_text(
                    f"🎙️ ჩაწერა დაიწყო\nwყarო: `{source}`", parse_mode="Markdown"
                )
            else:
                await update.message.reply_text(
                    "❌ მიკროფონი ვერ მოიძებნა. სცადე `/mic start` მოგვიანებით.",
                    parse_mode="Markdown"
                )
        else:
            await update.message.reply_text("კარგი, არ ჩავრთავთ.")
        return

    # ტერმინალის ინტერაქტიური რეჟიმი
    if terminal_active and is_authorized():
        if text.startswith("/"):
            # /ით დაწყებული შეიძლება იყოს ბოტის ბრძანება — გავუშვათ
            return

        wait = await update.message.reply_text("⏳")
        result = await _run_command_in_session(text)
        out = _truncate(f"`{terminal_cwd}` $ `{text}`\n\n{result}")
        await wait.edit_text(out, parse_mode="Markdown")
        return

    # ავტორიზაციის გარეშე
    if not is_authorized():
        await update.message.reply_text("გამოიყენე /start <პაროლი>")

# ────────────────────────────────────────────────
# ბოტის გაშვება
# ────────────────────────────────────────────────
def main():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise ValueError("BOT_TOKEN არ არის შევსებული! შეცვალე controller.py-ში.")

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("terminal", cmd_terminal))
    app.add_handler(CommandHandler("mic", cmd_mic))
    app.add_handler(CommandHandler("bluetooth", cmd_bluetooth))
    app.add_handler(CommandHandler("url", cmd_url))

    # ფოტოები — TEXT handler-მდე
    app.add_handler(MessageHandler(filters.PHOTO, handle_photos))

    # ყველა სხვა ტექსტი
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, any_message))

    print("✅ ბოტი ირთვება...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
