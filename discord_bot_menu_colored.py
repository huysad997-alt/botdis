import os

import asyncio

import datetime

import logging

import re

import shutil

from pathlib import Path



import discord

from discord.ext import commands

from discord import app_commands

from dotenv import load_dotenv
from google import genai
from google.genai import types



load_dotenv()



TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
DISCORD_GUILD_ID = os.getenv("DISCORD_GUILD_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
CHAT_CHANNEL_ID_RAW = os.getenv("CHAT_CHANNEL_ID", "").strip()
CHAT_SYSTEM_PROMPT = os.getenv(
    "CHAT_SYSTEM_PROMPT",
    "Bạn là trợ lý AI thân thiện trong Discord. Trả lời bằng tiếng Việt tự nhiên, rõ ràng, ngắn gọn khi phù hợp. Không giả vờ có quyền quản trị hoặc đã thực hiện hành động bên ngoài.",
).strip()

ADMIN_IDS = {

    int(value.strip())

    for value in os.getenv("BOT_ADMIN_IDS", "").split(",")

    if value.strip().isdigit()

}



BASE_DIR = Path(__file__).resolve().parent

MUSIC_DIR = BASE_DIR / "music"

MUSIC_DIR.mkdir(exist_ok=True)



MIN_DELAY = 1

MAX_MESSAGES = 100

MAX_MUSIC_SIZE = 100 * 1024 * 1024



logging.basicConfig(level=logging.INFO)

log = logging.getLogger("discord-menu-bot")





def is_admin(interaction: discord.Interaction) -> bool:

    if interaction.user.id in ADMIN_IDS:

        return True



    permissions = getattr(interaction.user, "guild_permissions", None)

    return bool(permissions and permissions.administrator)





async def require_admin(interaction: discord.Interaction) -> bool:

    if not is_admin(interaction):

        message = "⛔ Mày không có quyền điều khiển bot."

        if interaction.response.is_done():

            await interaction.followup.send(message, ephemeral=True)

        else:

            await interaction.response.send_message(

                message, ephemeral=True

            )

        return False

    return True





intents = discord.Intents.default()

intents.guilds = True

intents.voice_states = True

intents.messages = True
intents.message_content = True  # Bật Message Content Intent trong Discord Developer Portal.



bot = commands.Bot(command_prefix="!", intents=intents)

# CHAT AI: khi bật bằng nút trong /menu, dùng chính kênh nơi người quản trị bấm nút.
# CHAT_CHANNEL_ID trong Environment Variables chỉ là kênh mặc định ban đầu (nếu có).
chat_channel_id = int(CHAT_CHANNEL_ID_RAW) if CHAT_CHANNEL_ID_RAW.isdigit() else 0
chat_ai_enabled = os.getenv("CHAT_AI_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
# Google Gemini SDK; dùng API key từ Google AI Studio.
gemini_client = (
    genai.Client(api_key=GEMINI_API_KEY)
    if GEMINI_API_KEY else None
)
# Lịch sử theo từng người dùng/kênh, giữ tối đa 12 lượt trao đổi trong RAM.
chat_histories: dict[tuple[str, int, int], list[dict[str, str]]] = {}
CHAT_HISTORY_MESSAGES = 24
CHAT_MAX_INPUT = 4000

async def generate_ai_reply(history_key: tuple[str, int, int], user_text: str) -> str:
    if gemini_client is None:
        raise RuntimeError("Thiếu GEMINI_API_KEY trong Environment Variables của hosting.")
    text = user_text.strip()
    if not text:
        return "Mày gửi nội dung trước đã."
    if len(text) > CHAT_MAX_INPUT:
        text = text[:CHAT_MAX_INPUT]
    history = chat_histories.setdefault(history_key, [])
    history.append({"role": "user", "content": text})
    history[:] = history[-CHAT_HISTORY_MESSAGES:]

    # Gemini dùng role "model" cho câu trả lời của AI.
    contents = []
    for item in history:
        role = "user" if item["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": item["content"]}]})
    response = await gemini_client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=CHAT_SYSTEM_PROMPT,
            max_output_tokens=700,
            temperature=0.8,
        ),
    )
    answer = (response.text or "").strip()
    if not answer:
        answer = "Tao chưa tạo được câu trả lời lần này. Thử nhắn lại nhé."
    history.append({"role": "assistant", "content": answer})
    history[:] = history[-CHAT_HISTORY_MESSAGES:]
    return answer

async def send_long_reply(target, content: str, *, reply_to: discord.Message | None = None):
    # Discord message content limit is 2000 chars; split conservatively.
    chunks = [content[i:i+1900] for i in range(0, len(content), 1900)] or ["(Không có nội dung trả lời)"]
    for index, chunk in enumerate(chunks):
        if index == 0 and reply_to is not None:
            await reply_to.reply(chunk, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        else:
            await target.send(chunk, allowed_mentions=discord.AllowedMentions.none())



# Trạng thái tác vụ gửi tin nhắn theo server
spam_tasks: dict[int, asyncio.Task] = {}

spam_stop: dict[int, asyncio.Event] = {}

# Tác vụ tự xóa tin nhắn định kỳ theo từng server.
cleanup_tasks: dict[int, asyncio.Task] = {}

cleanup_stop: dict[int, asyncio.Event] = {}

# Đường dẫn nhạc đang phát lặp theo server; xóa key sẽ dừng vòng lặp.
looping_music_paths: dict[int, Path] = {}
playlist_music_paths: dict[int, list[Path]] = {}
playlist_music_index: dict[int, int] = {}
audio_filter_enabled: set[int] = set()


def ffmpeg_audio_options(guild_id: int) -> str:
    # Full sound preset: reduce low rumble, gently denoise, add presence/body,
    # control dynamics and tame peaks. Applies to both speech and music.
    if guild_id in audio_filter_enabled:
        filters = (
            "highpass=f=70:p=2,"
            "afftdn=nr=10:nf=-25:tn=1,"
            "equalizer=f=120:t=q:w=1:g=2,"
            "equalizer=f=2500:t=q:w=1:g=3,"
            "acompressor=threshold=0.125:ratio=3:attack=20:release=250,"
            "alimiter=limit=0.95"
        )
        return f'-vn -af "{filters}"'
    return "-vn"


# Lưu quyền chat trước khi cấm; dữ liệu này nằm trong RAM, mất khi bot khởi động lại.
chat_overwrite_backup: dict[tuple[int, int, int], discord.PermissionOverwrite | None] = {}





def get_voice(guild: discord.Guild):

    return guild.voice_client





async def stop_spam(guild_id: int):

    event = spam_stop.get(guild_id)

    task = spam_tasks.get(guild_id)



    if event:

        event.set()



    if task and task is not asyncio.current_task():

        task.cancel()

        try:

            await task

        except asyncio.CancelledError:

            pass



    spam_tasks.pop(guild_id, None)

    spam_stop.pop(guild_id, None)





AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus"}


def list_audio_files() -> list[Path]:
    """List audio files uploaded to the hosting's music/ directory."""
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(
        (path for path in MUSIC_DIR.iterdir()
         if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
         and path.stat().st_size <= MAX_MUSIC_SIZE),
        key=lambda path: path.name.lower(),
    )


def start_looping_audio(guild_id: int, voice: discord.VoiceClient, path: Path) -> None:

    """Phát file lặp lại; lỗi khởi động được ném về giao diện để báo rõ."""

    ffmpeg_path = shutil.which("ffmpeg")

    if not ffmpeg_path:

        raise RuntimeError(

            "Không tìm thấy FFmpeg. Hãy cài FFmpeg và thêm thư mục bin vào PATH, "

            "sau đó đóng/mở lại Terminal và bot."

        )

    if not path.is_file():

        raise FileNotFoundError(f"Không tìm thấy file âm thanh: {path}")

    if not voice.is_connected():

        raise RuntimeError("Bot không còn kết nối voice room.")



    looping_music_paths[guild_id] = path



    def play_next() -> None:

        if looping_music_paths.get(guild_id) != path:

            return

        if not voice.is_connected():

            looping_music_paths.pop(guild_id, None)

            return

        try:

            source = discord.FFmpegPCMAudio(

                str(path), executable=ffmpeg_path,

                before_options="-nostdin", options=ffmpeg_audio_options(guild_id)

            )



            def after_play(error: Exception | None) -> None:

                if error:

                    log.error("Lỗi phát audio lặp: %s", error, exc_info=error)

                try:

                    voice.loop.call_soon_threadsafe(play_next)

                except Exception:

                    log.exception("Không thể lên lịch phát lại audio")



            voice.play(source, after=after_play)

        except Exception:

            looping_music_paths.pop(guild_id, None)

            log.exception("Không thể phát lặp file audio: %s", path)



    # Kiểm tra khởi tạo nguồn và voice.play ngay trong lượt bấm nút.
    source = discord.FFmpegPCMAudio(

        str(path), executable=ffmpeg_path,

        before_options="-nostdin", options=ffmpeg_audio_options(guild_id)

    )

    try:

        voice.play(source, after=lambda error: _loop_after(guild_id, voice, path, error))

    except Exception:

        looping_music_paths.pop(guild_id, None)

        source.cleanup()

        raise





def _loop_after(guild_id: int, voice: discord.VoiceClient, path: Path,

                error: Exception | None) -> None:

    if error:

        log.error("Lỗi phát audio lặp: %s", error)

    try:

        voice.loop.call_soon_threadsafe(_play_loop_again, guild_id, voice, path)

    except Exception:

        log.exception("Không thể lên lịch phát lại audio")





def _play_loop_again(guild_id: int, voice: discord.VoiceClient, path: Path) -> None:

    if looping_music_paths.get(guild_id) != path or not voice.is_connected():

        return

    try:

        ffmpeg_path = shutil.which("ffmpeg")

        if not ffmpeg_path:

            raise RuntimeError("Không tìm thấy FFmpeg trong PATH.")

        source = discord.FFmpegPCMAudio(

            str(path), executable=ffmpeg_path,

            before_options="-nostdin", options=ffmpeg_audio_options(guild_id)

        )

        voice.play(source, after=lambda error: _loop_after(guild_id, voice, path, error))

    except Exception:

        looping_music_paths.pop(guild_id, None)

        log.exception("Không thể phát lại file audio: %s", path)





class MusicModal(discord.ui.Modal, title="Phát nhạc MP3"):

    filename = discord.ui.TextInput(

        label="Tên file MP3 trong thư mục music",

        placeholder="nhacnen.mp3",

        max_length=100,

    )



    async def on_submit(self, interaction: discord.Interaction):

        if not await require_admin(interaction):

            return



        if not interaction.guild:

            await interaction.response.send_message(

                "Lệnh chỉ dùng trong server.", ephemeral=True

            )

            return



        name = Path(str(self.filename).strip()).name

        if not name.lower().endswith(".mp3"):

            await interaction.response.send_message(

                "Chỉ chấp nhận file MP3.", ephemeral=True

            )

            return



        path = (MUSIC_DIR / name).resolve()

        if path.parent != MUSIC_DIR.resolve() or not path.is_file():

            await interaction.response.send_message(

                "Không tìm thấy file trong thư mục music/.",

                ephemeral=True,

            )

            return



        if path.stat().st_size > MAX_MUSIC_SIZE:

            await interaction.response.send_message(

                "File vượt quá giới hạn 100 MB.", ephemeral=True

            )

            return



        voice = get_voice(interaction.guild)

        if not voice or not voice.is_connected():

            await interaction.response.send_message(

                "Bot chưa vào voice room. Bấm Treo room trước.",

                ephemeral=True,

            )

            return



        await interaction.response.defer(ephemeral=True)



        try:

            if voice.is_playing() or voice.is_paused():

                voice.stop()



            source = discord.FFmpegPCMAudio(

                str(path),

                before_options="-nostdin",

                options=ffmpeg_audio_options(guild_id),

            )

            voice.play(source)

            await interaction.followup.send(

                f"🎵 Đang phát: **{name}**", ephemeral=True

            )

        except Exception:

            log.exception("Không phát được MP3")

            await interaction.followup.send(

                "Không phát được nhạc. Kiểm tra FFmpeg và file MP3.",

                ephemeral=True,

            )





class SpamModal(discord.ui.Modal, title="Thiết lập gửi tin nhắn"):

    channel_id = discord.ui.TextInput(

        label="ID kênh cần gửi",

        placeholder="123456789012345678",

        max_length=25,

    )

    content = discord.ui.TextInput(

        label="Nội dung tin nhắn",

        style=discord.TextStyle.paragraph,

        max_length=1500,

    )

    amount = discord.ui.TextInput(

        label="Số tin (1–100) hoặc nhập 0 để chạy liên tục",

        placeholder="10",

        max_length=3,

    )

    delay = discord.ui.TextInput(

        label="Khoảng nghỉ mỗi tin (giây, tối thiểu 5)",

        default="5",

        max_length=5,

    )

    tag_member = discord.ui.TextInput(

        label="ID/@mention cần tag (tùy chọn)",

        placeholder="Để trống nếu không muốn tag",

        required=False,

        max_length=30,

    )



    async def on_submit(self, interaction: discord.Interaction):

        if not await require_admin(interaction):

            return



        guild = interaction.guild

        if not guild:

            await interaction.response.send_message(

                "Chỉ dùng trong server.", ephemeral=True

            )

            return



        try:

            channel_id = int(str(self.channel_id).strip())

            amount = int(str(self.amount).strip())

            delay = float(str(self.delay).strip())

        except ValueError:

            await interaction.response.send_message(

                "ID, số lượng và khoảng nghỉ phải hợp lệ.",

                ephemeral=True,

            )

            return



        if amount < 0 or amount > MAX_MESSAGES:

            await interaction.response.send_message(

                "Số lượng hợp lệ: 0–100; 0 nghĩa là chạy liên tục.",

                ephemeral=True,

            )

            return



        if delay < MIN_DELAY or delay > 3600:

            await interaction.response.send_message(

                "Khoảng nghỉ phải từ 1 đến 3600 giây.",

                ephemeral=True,

            )

            return



        channel = guild.get_channel(channel_id)

        if not isinstance(channel, discord.TextChannel):

            await interaction.response.send_message(

                "Không tìm thấy kênh văn bản trong server này.",

                ephemeral=True,

            )

            return



        permissions = channel.permissions_for(guild.me)

        if not permissions.send_messages:

            await interaction.response.send_message(

                "Bot không có quyền gửi tin nhắn ở kênh đó.",

                ephemeral=True,

            )

            return



        if guild.id in spam_tasks:

            await interaction.response.send_message(

                "Đang có tác vụ gửi tin. Hãy dừng tác vụ đó trước.",

                ephemeral=True,

            )

            return



        message = str(self.content).strip()

        if not message:

            await interaction.response.send_message(

                "Nội dung tin nhắn không được để trống.",

                ephemeral=True,

            )

            return



        # Chỉ tag một thành viên được chỉ định rõ ràng; không cho phép @everyone/@here.
        tag_raw = str(self.tag_member).strip()

        tagged_member = None

        if tag_raw:

            match = re.fullmatch(r"<@!?(\d{15,25})>|(\d{15,25})", tag_raw)

            if not match:

                await interaction.response.send_message(

                    "Ô tag cần ID thành viên hoặc dạng mention như <@123456789012345678>.",

                    ephemeral=True,

                )

                return

            tagged_id = int(match.group(1) or match.group(2))

            tagged_member = guild.get_member(tagged_id)

            if tagged_member is None:

                await interaction.response.send_message(

                    "Không tìm thấy thành viên cần tag trong server này.",

                    ephemeral=True,

                )

                return



        outgoing_message = (

            f"{message} {tagged_member.mention}" if tagged_member else message

        )

        allowed_mentions = discord.AllowedMentions(

            everyone=False,

            users=[tagged_member] if tagged_member else False,

            roles=False,

            replied_user=False,

        )



        await interaction.response.send_message(

            f"Đã bắt đầu gửi trong {channel.mention}. "

            f"{'Tag ' + tagged_member.display_name + '. ' if tagged_member else 'Không tag thành viên. '}"

            f"{'Liên tục đến khi bấm Dừng spam' if amount == 0 else f'Tối đa {amount} tin'}. "

            f"Khoảng nghỉ: {delay:g} giây.",

            ephemeral=True,

        )



        stop_event = asyncio.Event()

        spam_stop[guild.id] = stop_event



        async def worker():

            sent = 0

            try:

                while not stop_event.is_set():

                    if amount and sent >= amount:

                        break



                    await channel.send(

                        outgoing_message,

                        allowed_mentions=allowed_mentions,

                    )

                    sent += 1



                    if amount and sent >= amount:

                        break



                    try:

                        await asyncio.wait_for(

                            stop_event.wait(), timeout=delay

                        )

                    except asyncio.TimeoutError:

                        pass

            except asyncio.CancelledError:

                raise

            except discord.Forbidden:

                log.warning("Bot thiếu quyền gửi tin ở %s", channel.id)

            except discord.HTTPException:

                log.exception("Discord từ chối gửi tin")

            finally:

                spam_tasks.pop(guild.id, None)

                spam_stop.pop(guild.id, None)

                log.info("Tác vụ gửi tin kết thúc; đã gửi %s tin", sent)



        spam_tasks[guild.id] = asyncio.create_task(worker())





class ScheduledCleanupModal(discord.ui.Modal, title="Xóa tin nhắn trong khoảng thời gian"):

    channel_id = discord.ui.TextInput(

        label="ID kênh cần xóa tin nhắn",

        placeholder="123456789012345678",

        max_length=25,

    )

    hours = discord.ui.TextInput(

        label="Xóa tin nhắn trong bao nhiêu giờ trước?",

        placeholder="2",

        default="2",

        max_length=4,

    )

    minutes = discord.ui.TextInput(

        label="Và bao nhiêu phút trước?",

        placeholder="17",

        default="17",

        max_length=4,

    )



    async def on_submit(self, interaction: discord.Interaction):

        if not await require_admin(interaction):

            return

        guild = interaction.guild

        if guild is None:

            await interaction.response.send_message("Chỉ dùng trong server.", ephemeral=True)

            return

        try:

            channel_id = int(str(self.channel_id).strip())

            hours = int(str(self.hours).strip())

            minutes = int(str(self.minutes).strip())

        except ValueError:

            await interaction.response.send_message("ID kênh, giờ và phút phải là số nguyên hợp lệ.", ephemeral=True)

            return



        age_seconds = hours * 3600 + minutes * 60

        # Bulk delete của Discord không xóa được tin nhắn cũ hơn 14 ngày.
        if hours < 0 or minutes < 0 or age_seconds < 60 or age_seconds > 14 * 24 * 3600:

            await interaction.response.send_message(

                "Khoảng thời gian phải từ 1 phút đến 14 ngày; giờ/phút không được âm.",

                ephemeral=True,

            )

            return



        channel = guild.get_channel(channel_id)

        if not isinstance(channel, discord.TextChannel):

            await interaction.response.send_message("Không tìm thấy kênh văn bản trong server này.", ephemeral=True)

            return

        permissions = channel.permissions_for(guild.me) if guild.me else None

        if not permissions or not permissions.view_channel or not permissions.read_message_history or not permissions.manage_messages:

            await interaction.response.send_message(

                "Bot cần quyền View Channel, Read Message History và Manage Messages tại kênh đó.",

                ephemeral=True,

            )

            return



        cutoff = discord.utils.utcnow() - datetime.timedelta(seconds=age_seconds)

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:

            deleted = await channel.purge(

                limit=None,

                check=lambda message: message.created_at >= cutoff,

                bulk=True,

                reason=f"Recent message cleanup requested by {interaction.user}",

            )

            await interaction.followup.send(

                f"🧹 Đã xóa **{len(deleted)} tin nhắn** trong {channel.mention} được gửi trong "

                f"{hours} giờ {minutes} phút gần nhất. Tin nhắn cũ hơn khoảng thời gian này được giữ lại.",

                ephemeral=True,

            )

            log.info("Đã xóa %s tin nhắn trong %s, khoảng %s giờ %s phút", len(deleted), channel.id, hours, minutes)

        except discord.Forbidden:

            await interaction.followup.send("Bot không có quyền xóa tin nhắn trong kênh này.", ephemeral=True)

        except discord.HTTPException:

            log.exception("Lỗi Discord API khi xóa tin nhắn trong channel %s", channel.id)

            await interaction.followup.send("Discord API gặp lỗi khi xóa tin nhắn. Kiểm tra log của bot.",

                                            ephemeral=True)





class ChatControlModal(discord.ui.Modal, title="Cấm chat thành viên"):

    member_id = discord.ui.TextInput(

        label="ID thành viên cần cấm chat",

        placeholder="123456789012345678",

        max_length=25,

    )

    channel_id = discord.ui.TextInput(

        label="ID kênh cần cấm chat",

        placeholder="123456789012345678",

        max_length=25,

    )



    async def on_submit(self, interaction: discord.Interaction):

        if not await require_admin(interaction):

            return

        guild = interaction.guild

        if guild is None:

            await interaction.response.send_message("Chỉ dùng trong server.", ephemeral=True)

            return

        try:

            member_id = int(str(self.member_id).strip())

            channel_id = int(str(self.channel_id).strip())

        except ValueError:

            await interaction.response.send_message("ID thành viên/kênh không hợp lệ.", ephemeral=True)

            return

        member = guild.get_member(member_id)

        channel = guild.get_channel(channel_id)

        if member is None or not isinstance(channel, discord.TextChannel):

            await interaction.response.send_message("Không tìm thấy thành viên hoặc kênh văn bản trong server.",

                                                    ephemeral=True)

            return

        if member.id == guild.owner_id or member.guild_permissions.administrator:

            await interaction.response.send_message(

                "Không thể cấm chat thành viên là chủ server hoặc có quyền Administrator.", ephemeral=True)

            return

        me = guild.me

        if me is None or not channel.permissions_for(me).manage_roles:

            await interaction.response.send_message("Bot cần quyền Manage Permissions ở kênh đó.", ephemeral=True)

            return

        key = (guild.id, channel.id, member.id)

        if key not in chat_overwrite_backup:

            # None có nghĩa là thành viên chưa có overwrite riêng ở kênh này.
            chat_overwrite_backup[key] = channel.overwrites.get(member)

        overwrite = channel.overwrites_for(member)

        overwrite.send_messages = False

        overwrite.send_messages_in_threads = False

        try:

            await channel.set_permissions(member, overwrite=overwrite,

                                          reason=f"Chat restriction by {interaction.user} via bot menu")

        except discord.Forbidden:

            await interaction.response.send_message(

                "Discord từ chối thay đổi quyền. Kiểm tra thứ tự role và quyền bot.", ephemeral=True)

            return

        except discord.HTTPException:

            log.exception("Không thể cấm chat thành viên")

            await interaction.response.send_message("Không thể cập nhật quyền do lỗi Discord API.", ephemeral=True)

            return

        await interaction.response.send_message(

            f"🔇 Đã cấm {member.mention} gửi tin trong {channel.mention}. Dùng nút Khôi phục chat để hoàn tác.",

            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())





class RestoreChatModal(discord.ui.Modal, title="Khôi phục quyền chat"):

    member_id = discord.ui.TextInput(label="ID thành viên", max_length=25)

    channel_id = discord.ui.TextInput(label="ID kênh", max_length=25)



    async def on_submit(self, interaction: discord.Interaction):

        if not await require_admin(interaction):

            return

        guild = interaction.guild

        if guild is None:

            await interaction.response.send_message("Chỉ dùng trong server.", ephemeral=True)

            return

        try:

            member_id = int(str(self.member_id).strip())

            channel_id = int(str(self.channel_id).strip())

        except ValueError:

            await interaction.response.send_message("ID thành viên/kênh không hợp lệ.", ephemeral=True)

            return

        member = guild.get_member(member_id)

        channel = guild.get_channel(channel_id)

        if member is None or not isinstance(channel, discord.TextChannel):

            await interaction.response.send_message("Không tìm thấy thành viên hoặc kênh văn bản trong server.",

                                                    ephemeral=True)

            return

        me = guild.me

        if me is None or not channel.permissions_for(me).manage_roles:

            await interaction.response.send_message("Bot cần quyền Manage Permissions ở kênh đó.", ephemeral=True)

            return

        key = (guild.id, channel.id, member.id)

        if key not in chat_overwrite_backup:

            await interaction.response.send_message(

                "Không có bản quyền chat đã lưu cho cặp thành viên/kênh này trong phiên bot hiện tại.", ephemeral=True)

            return

        original = chat_overwrite_backup.pop(key)

        try:

            await channel.set_permissions(member, overwrite=original,

                                          reason=f"Restore chat permissions by {interaction.user} via bot menu")

        except discord.Forbidden:

            chat_overwrite_backup[key] = original

            await interaction.response.send_message(

                "Discord từ chối khôi phục quyền. Kiểm tra thứ tự role và quyền bot.", ephemeral=True)

            return

        except discord.HTTPException:

            chat_overwrite_backup[key] = original

            log.exception("Không thể khôi phục quyền chat")

            await interaction.response.send_message("Không thể khôi phục quyền do lỗi Discord API.", ephemeral=True)

            return

        await interaction.response.send_message(

            f"🔊 Đã khôi phục quyền chat ban đầu cho {member.mention} tại {channel.mention}.", ephemeral=True,

            allowed_mentions=discord.AllowedMentions.none())






def start_rotating_playlist(guild_id: int, voice: discord.VoiceClient, paths: list[Path]) -> None:
    """Play selected files one by one, then cycle back to the first forever."""
    valid_paths = [p.resolve() for p in paths if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS]
    if not valid_paths:
        raise RuntimeError("Không có file audio hợp lệ trong danh sách đã chọn.")
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise RuntimeError("Không tìm thấy FFmpeg trong PATH.")

    playlist_music_paths[guild_id] = valid_paths
    playlist_music_index[guild_id] = 0
    looping_music_paths.pop(guild_id, None)

    def play_current() -> None:
        queue = playlist_music_paths.get(guild_id)
        if not queue or not voice.is_connected():
            playlist_music_paths.pop(guild_id, None)
            playlist_music_index.pop(guild_id, None)
            return
        index = playlist_music_index.get(guild_id, 0) % len(queue)
        path = queue[index]
        if not path.is_file():
            log.warning("Bỏ qua file đã bị xóa khỏi playlist: %s", path)
            playlist_music_index[guild_id] = (index + 1) % len(queue)
            voice.loop.call_soon_threadsafe(play_current)
            return
        try:
            source = discord.FFmpegPCMAudio(
                str(path), executable=ffmpeg_path,
                before_options="-nostdin", options=ffmpeg_audio_options(guild_id)
            )

            def after_play(error: Exception | None) -> None:
                if error:
                    log.error("Lỗi phát playlist %s: %s", path.name, error)
                def advance() -> None:
                    if guild_id not in playlist_music_paths:
                        return
                    playlist_music_index[guild_id] = (
                        playlist_music_index.get(guild_id, 0) + 1
                    ) % len(playlist_music_paths[guild_id])
                    play_current()
                try:
                    voice.loop.call_soon_threadsafe(advance)
                except Exception:
                    log.exception("Không thể chuyển bài trong playlist")

            voice.play(source, after=after_play)
        except Exception:
            log.exception("Không thể phát file trong playlist: %s", path)
            playlist_music_index[guild_id] = (index + 1) % len(queue)
            try:
                voice.loop.call_soon_threadsafe(play_current)
            except Exception:
                pass

    play_current()


class AudioFileSelect(discord.ui.Select):
    def __init__(self, files: list[Path]):
        options = [
            discord.SelectOption(
                label=path.name[:100],
                value=path.name,
                description=f"{path.suffix.lower()} · {path.stat().st_size // (1024 * 1024)} MB",
            )
            for path in files[:25]
        ]
        super().__init__(
            placeholder="Chọn nhiều bài để phát luân phiên",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        guild = interaction.guild
        voice = guild.voice_client if guild else None
        if not guild or not voice or not voice.is_connected():
            await interaction.response.send_message(
                "Bot chưa vào voice room. Bấm Treo room trước.", ephemeral=True
            )
            return

        selected_paths = []
        for selected_name in self.values:
            name = Path(selected_name).name
            path = (MUSIC_DIR / name).resolve()
            if path.parent != MUSIC_DIR.resolve() or not path.is_file():
                continue
            if path.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            if path.stat().st_size > MAX_MUSIC_SIZE:
                continue
            selected_paths.append(path)

        if not selected_paths:
            await interaction.response.send_message(
                "Không tìm thấy file audio hợp lệ trong lựa chọn.", ephemeral=True
            )
            return

        try:
            looping_music_paths.pop(guild.id, None)
            if voice.is_playing() or voice.is_paused():
                voice.stop()
            start_rotating_playlist(guild.id, voice, selected_paths)
            names = "\n".join(f"• {p.name}" for p in selected_paths[:15])
            if len(selected_paths) > 15:
                names += f"\n• ... và {len(selected_paths) - 15} bài khác"
            await interaction.response.send_message(
                f"🔁 Đã bật phát luân phiên **{len(selected_paths)} bài**. "
                f"Sau bài cuối sẽ quay lại bài đầu.\n{names}",
                ephemeral=True,
            )
        except Exception as exc:
            log.exception("Không thể bắt đầu playlist")
            await interaction.response.send_message(
                f"Không phát được playlist: `{type(exc).__name__}: {str(exc)[:400]}`. "
                "Kiểm tra FFmpeg và quyền Speak.", ephemeral=True
            )



class AudioFileSelectView(discord.ui.View):
    def __init__(self, files: list[Path]):
        super().__init__(timeout=120)
        self.add_item(AudioFileSelect(files))


class MainMenu(discord.ui.View):

    def __init__(self):

        super().__init__(timeout=300)
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.label in {"Bật CHAT AI", "Tắt CHAT AI"}:
                child.label = "Tắt CHAT AI" if chat_ai_enabled else "Bật CHAT AI"
                child.style = discord.ButtonStyle.danger if chat_ai_enabled else discord.ButtonStyle.success
    @discord.ui.button(

        label="Treo room",

        style=discord.ButtonStyle.primary,

        row=0,

    )

    async def join_voice(self, interaction: discord.Interaction,

                         button: discord.ui.Button):

        if not await require_admin(interaction):

            return



        guild = interaction.guild

        member = interaction.user



        if not guild or not isinstance(member, discord.Member):

            await interaction.response.send_message(

                "Chỉ dùng trong server.", ephemeral=True

            )

            return



        voice_channel = member.voice.channel if member.voice else None

        if not voice_channel:

            await interaction.response.send_message(

                "Mày phải vào voice room trước.", ephemeral=True

            )

            return



        await interaction.response.defer(ephemeral=True, thinking=True)

        try:

            # Kiểm tra quyền thực tế của bot tại đúng voice channel đích.
            bot_member = guild.me

            if bot_member is None:

                raise RuntimeError("Không lấy được thông tin thành viên bot trong server.")



            perms = voice_channel.permissions_for(bot_member)

            missing = []

            if not perms.view_channel:

                missing.append("View Channel")

            if not perms.connect:

                missing.append("Connect")

            if missing:

                await interaction.followup.send(

                    "❌ Bot thiếu quyền tại voice room này: **" + ", ".join(missing) + "**.\n"

                                                                                      "Hãy kiểm tra quyền ghi đè của chính channel/category và role của bot.",

                    ephemeral=True,

                )

                return



            voice = guild.voice_client

            if voice and voice.is_connected():

                if voice.channel != voice_channel:

                    await voice.move_to(voice_channel, timeout=20)

            else:

                # Timeout rõ ràng giúp tránh chờ quá lâu khi voice gateway/mạng lỗi.
                await voice_channel.connect(timeout=20, reconnect=True, self_deaf=True)



            await interaction.followup.send(

                f"🔊 Bot đã vào **{voice_channel.name}**.\n"

                "Nếu không phát được âm thanh, kiểm tra quyền Speak và FFmpeg.",

                ephemeral=True,

            )

        except discord.Forbidden as e:

            log.exception("Discord từ chối kết nối voice")

            await interaction.followup.send(

                "❌ Discord từ chối kết nối voice (Forbidden). Kiểm tra quyền Connect và quyền ghi đè của channel/category.\n"

                f"Chi tiết: `{str(e)[:500] or 'Không có chi tiết từ Discord'}`",

                ephemeral=True,

            )

        except (asyncio.TimeoutError, TimeoutError) as e:

            log.exception("Hết thời gian chờ khi kết nối voice")

            await interaction.followup.send(

                "❌ Kết nối voice bị timeout. Nếu quyền Connect đã đúng, hãy kiểm tra mạng/hosting có chặn kết nối Discord Voice Gateway hoặc UDP không.\n"

                f"Chi tiết: `{str(e)[:500] or type(e).__name__}`",

                ephemeral=True,

            )

        except Exception as e:

            log.exception("Lỗi kết nối voice (%s)", type(e).__name__)

            await interaction.followup.send(

                "❌ Không vào được room. Bot đã ghi log lỗi đầy đủ trong Terminal.\n"

                f"Loại lỗi: `{type(e).__name__}`\n"

                f"Chi tiết: `{str(e)[:700] or 'Không có thông tin chi tiết'}`",

                ephemeral=True,

            )



    @discord.ui.button(

        label="Chọn file & phát lặp",

        style=discord.ButtonStyle.success,

        row=0,

    )

    async def play_music(self, interaction: discord.Interaction,

                         button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        guild = interaction.guild

        voice = guild.voice_client if guild else None

        if not voice or not voice.is_connected():

            await interaction.response.send_message(

                "Bot chưa vào voice room. Bấm Treo room trước.", ephemeral=True

            )

            return



        files = list_audio_files()
        if not files:
            await interaction.response.send_message(
                f"Thư mục `music/` chưa có file audio hợp lệ (tối đa {MAX_MUSIC_SIZE // (1024 * 1024)} MB mỗi file). "
                "Tải file lên hosting rồi thử lại.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Chọn một hoặc nhiều file audio; bot sẽ phát luân phiên rồi lặp lại danh sách:",
            view=AudioFileSelectView(files),
            ephemeral=True,
        )


    @discord.ui.button(

        label="Rời room",

        style=discord.ButtonStyle.danger,

        row=0,

    )

    async def leave_voice(self, interaction: discord.Interaction,

                          button: discord.ui.Button):

        if not await require_admin(interaction):

            return



        voice = interaction.guild.voice_client if interaction.guild else None

        if not voice or not voice.is_connected():

            await interaction.response.send_message(

                "Bot hiện không ở voice room.", ephemeral=True

            )

            return



        if interaction.guild:

            looping_music_paths.pop(interaction.guild.id, None)
            playlist_music_paths.pop(interaction.guild.id, None)
            playlist_music_index.pop(interaction.guild.id, None)

        if voice.is_playing() or voice.is_paused():

            voice.stop()

        await voice.disconnect(force=True)

        await interaction.response.send_message(

            "🚪 Bot đã rời voice room.", ephemeral=True

        )



    @discord.ui.button(

        label="Tạm dừng",

        style=discord.ButtonStyle.secondary,

        row=1,

    )

    async def pause_music(self, interaction: discord.Interaction,

                          button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        voice = interaction.guild.voice_client if interaction.guild else None

        if voice and voice.is_playing():

            voice.pause()

            msg = "Đã tạm dừng nhạc."

        else:

            msg = "Không có nhạc đang phát."

        await interaction.response.send_message(msg, ephemeral=True)



    @discord.ui.button(

        label="Tiếp tục",

        style=discord.ButtonStyle.success,

        row=1,

    )

    async def resume_music(self, interaction: discord.Interaction,

                           button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        voice = interaction.guild.voice_client if interaction.guild else None

        if voice and voice.is_paused():

            voice.resume()

            msg = "Đã tiếp tục phát nhạc."

        else:

            msg = "Không có nhạc đang tạm dừng."

        await interaction.response.send_message(msg, ephemeral=True)



    @discord.ui.button(

        label="Dừng nhạc",

        style=discord.ButtonStyle.danger,

        row=1,

    )

    async def stop_music(self, interaction: discord.Interaction,

                         button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        voice = interaction.guild.voice_client if interaction.guild else None

        if voice and (voice.is_playing() or voice.is_paused()):

            if interaction.guild:

                looping_music_paths.pop(interaction.guild.id, None)

            voice.stop()

            msg = "Đã dừng nhạc và tắt chế độ phát lặp."

        else:

            msg = "Không có nhạc đang phát."

        await interaction.response.send_message(msg, ephemeral=True)



    @discord.ui.button(
        label="Bật preset âm thanh",
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def toggle_audio_filter(self, interaction: discord.Interaction,
                                  button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message(
                "Chỉ dùng trong server.", ephemeral=True
            )
            return

        guild_id = interaction.guild.id
        if guild_id in audio_filter_enabled:
            audio_filter_enabled.discard(guild_id)
            button.label = "Bật preset âm thanh"
            button.style = discord.ButtonStyle.secondary
            status = "🔈 Đã tắt preset âm thanh. Lượt phát tiếp theo dùng âm thanh gốc."
        else:
            audio_filter_enabled.add(guild_id)
            button.label = "Tắt preset âm thanh"
            button.style = discord.ButtonStyle.success
            status = (
                "🎚️ Đã bật preset tổng hợp: giảm ù trầm/tiếng gió, khử nhiễu nhẹ, "
                "tăng độ dày và độ rõ của giọng, nén động học và hạn chế đỉnh âm. "
                "Áp dụng cho cả giọng nói lẫn nhạc từ lượt phát tiếp theo. "
                "Bản nhạc có thể đổi màu âm đôi chút."
            )
        await interaction.response.send_message(status, ephemeral=True)

    @discord.ui.button(

        label="Gửi tin",

        style=discord.ButtonStyle.primary,

        row=2,

    )

    async def start_spam(self, interaction: discord.Interaction,

                         button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        await interaction.response.send_modal(SpamModal())



    @discord.ui.button(

        label="Dừng spam",

        style=discord.ButtonStyle.danger,

        row=2,

    )

    async def stop_spam_button(self, interaction: discord.Interaction,

                               button: discord.ui.Button):

        if not await require_admin(interaction):

            return



        if not interaction.guild:

            await interaction.response.send_message(

                "Chỉ dùng trong server.", ephemeral=True

            )

            return



        guild_id = interaction.guild.id

        if guild_id not in spam_tasks:

            await interaction.response.send_message(

                "Hiện không có tác vụ gửi tin.", ephemeral=True

            )

            return



        await stop_spam(guild_id)

        await interaction.response.send_message(

            "🛑 Đã yêu cầu dừng gửi tin.", ephemeral=True

        )



    @discord.ui.button(

        label="Danh sách MP3",

        style=discord.ButtonStyle.secondary,

        row=1,

    )

    async def list_music(self, interaction: discord.Interaction,

                         button: discord.ui.Button):

        if not await require_admin(interaction):

            return



        files = sorted(

            p.name for p in MUSIC_DIR.iterdir()

            if p.is_file() and p.suffix.lower() == ".mp3"

        )

        content = "\n".join(f"• `{name}`" for name in files)

        if not content:

            content = "Thư mục `music/` chưa có file MP3."



        await interaction.response.send_message(

            content[:1900], ephemeral=True

        )



    @discord.ui.button(

        label="Trạng thái",

        style=discord.ButtonStyle.primary,

        row=1,

    )

    async def status(self, interaction: discord.Interaction,

                     button: discord.ui.Button):

        if not await require_admin(interaction):

            return



        guild = interaction.guild

        voice = guild.voice_client if guild else None

        voice_text = (

            f"Đang ở **{voice.channel.name}**"

            if voice and voice.is_connected()

            else "Chưa vào room"

        )

        spam_text = (

            "Đang chạy"

            if guild and guild.id in spam_tasks

            else "Không chạy"

        )

        await interaction.response.send_message(

            f"**Trạng thái bot**\n"

            f"• Voice: {voice_text}\n"

            f"• Gửi tin: {spam_text}\n"

            f"• Thư mục MP3: `{MUSIC_DIR}`",

            ephemeral=True,

        )



    @discord.ui.button(

        label="Cấm chat",

        style=discord.ButtonStyle.danger,

        row=3,

    )

    async def mute_chat(self, interaction: discord.Interaction, button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        await interaction.response.send_modal(ChatControlModal())



    @discord.ui.button(

        label="Khôi phục chat",

        style=discord.ButtonStyle.success,

        row=3,

    )

    async def restore_chat(self, interaction: discord.Interaction, button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        await interaction.response.send_modal(RestoreChatModal())



    @discord.ui.button(
        label="Bật CHAT AI" if not chat_ai_enabled else "Tắt CHAT AI",
        style=discord.ButtonStyle.success if not chat_ai_enabled else discord.ButtonStyle.danger,
        row=4,
    )
    async def toggle_chat_ai(self, interaction: discord.Interaction, button: discord.ui.Button):
        global chat_ai_enabled
        if not await require_admin(interaction):
            return
        if not GEMINI_API_KEY:
            await interaction.response.send_message(
                "❌ Chưa cấu hình `GEMINI_API_KEY` trong Environment Variables của hosting.",
                ephemeral=True,
            )
            return
        global chat_channel_id
        if chat_ai_enabled:
            chat_ai_enabled = False
            button.label = "Bật CHAT AI"
            button.style = discord.ButtonStyle.success
            await interaction.response.edit_message(view=self)
            await interaction.followup.send(
                "🤖 CHAT AI đã **TẮT**. Bật lại bằng nút này ở kênh mà mày muốn AI hoạt động.",
                ephemeral=True,
            )
            return

        # Gắn AI vào đúng kênh nơi người quản trị vừa bấm nút.
        chat_channel_id = interaction.channel_id
        chat_ai_enabled = True
        button.label = "Tắt CHAT AI"
        button.style = discord.ButtonStyle.danger
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(
            f"🤖 CHAT AI đã **BẬT** trong kênh này: <#{chat_channel_id}>. Tin nhắn văn bản trong kênh này sẽ được AI trả lời. Lệnh `/chat` vẫn dùng được riêng.",
            ephemeral=True,
        )


    @discord.ui.button(

        label="Xóa theo thời gian",

        style=discord.ButtonStyle.primary,

        row=4,

    )

    async def scheduled_cleanup(self, interaction: discord.Interaction, button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        await interaction.response.send_modal(ScheduledCleanupModal())



    @discord.ui.button(

        label="Dừng xóa",

        style=discord.ButtonStyle.danger,

        row=4,

    )

    async def stop_cleanup_button(self, interaction: discord.Interaction, button: discord.ui.Button):

        if not await require_admin(interaction):

            return

        guild = interaction.guild

        if guild is None:

            await interaction.response.send_message("Chỉ dùng trong server.", ephemeral=True)

            return

        task = cleanup_tasks.get(guild.id)

        event = cleanup_stop.get(guild.id)

        if not task or task.done():

            await interaction.response.send_message("Server này không có lịch xóa tin nhắn đang chạy.", ephemeral=True)

            return

        if event:

            event.set()

        task.cancel()

        try:

            await task

        except asyncio.CancelledError:

            pass

        await interaction.response.send_message("🛑 Đã dừng lịch xóa tin nhắn định kỳ.", ephemeral=True)





@bot.event
async def on_ready():
    # Nếu cấu hình DISCORD_GUILD_ID, đồng bộ lệnh vào server đó để lệnh mới
    # (ví dụ /upload_audio) xuất hiện nhanh hơn thay vì chờ global sync.
    try:
        if DISCORD_GUILD_ID.isdigit():
            guild = discord.Object(id=int(DISCORD_GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            log.info("Đã đồng bộ %s slash command vào server %s.", len(synced), DISCORD_GUILD_ID)
        else:
            synced = await bot.tree.sync()
            log.info("Đã đồng bộ %s slash command toàn cục.", len(synced))
    except Exception:
        log.exception("Không đồng bộ được slash command")

    log.info("Đăng nhập thành công: %s (%s)", bot.user, bot.user.id)





@bot.tree.command(

    name="menu",

    description="Mở bảng điều khiển bot",

)

@app_commands.guild_only()

async def menu(interaction: discord.Interaction):

    if not await require_admin(interaction):

        return



    embed = discord.Embed(

        title="BẢNG ĐIỀU KHIỂN BOT",

        description=(

            "**TREO ROOM / ĐIỀU KHIỂN NHẠC**\n"

            "Dòng 1: Treo room · Chọn file và phát lặp · Rời room\n"

            "Dòng 2: Tạm dừng · Tiếp tục · Dừng nhạc · Danh sách MP3 · Trạng thái\n\n"

            "**GỬI TIN NHẮN**\n"

            "Dòng 3: Gửi tin · Dừng spam\n\n"

            "**QUẢN LÝ SERVER**\n"

            "Dòng 4: Cấm chat · Khôi phục chat\n"

            "Dòng 5: Xóa theo thời gian · Dừng xóa\n\n"

            "Chỉ admin được cấp quyền mới sử dụng bảng điều khiển."

        ),

        color=discord.Color.from_rgb(255, 255, 255),

    )

    embed.set_footer(text="CONTROL PANEL  •  discord.py  •  Admin only")



    await interaction.response.send_message(

        embed=embed,

        view=MainMenu(),

        ephemeral=True,

    )





@bot.tree.command(
    name="upload_audio",
    description="Tải một file nhạc từ máy lên kho nhạc của bot",
)
@app_commands.guild_only()
@app_commands.describe(file="Chọn file nhạc từ máy tính hoặc điện thoại")
async def upload_audio(interaction: discord.Interaction, file: discord.Attachment):
    """Admin uploads an audio attachment; files persist in the music/ directory."""
    if not await require_admin(interaction):
        return

    filename = Path(file.filename).name
    suffix = Path(filename).suffix.lower()
    if suffix not in AUDIO_EXTENSIONS:
        await interaction.response.send_message(
            "❌ Định dạng chưa hỗ trợ. Dùng: " + ", ".join(sorted(AUDIO_EXTENSIONS)),
            ephemeral=True,
        )
        return

    if file.size <= 0 or file.size > MAX_MUSIC_SIZE:
        await interaction.response.send_message(
            f"❌ File phải có dung lượng từ 1 byte đến {MAX_MUSIC_SIZE // (1024 * 1024)} MB.",
            ephemeral=True,
        )
        return

    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    # Remove path/control characters and preserve a safe extension.
    safe_stem = re.sub(r"[^\w .()\-]", "_", Path(filename).stem, flags=re.UNICODE).strip(" .")
    if not safe_stem:
        safe_stem = "audio"
    destination = MUSIC_DIR / f"{safe_stem}{suffix}"
    counter = 2
    while destination.exists():
        destination = MUSIC_DIR / f"{safe_stem} ({counter}){suffix}"
        counter += 1

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await file.save(destination)
    except Exception:
        log.exception("Không lưu được file audio tải lên")
        await interaction.followup.send(
            "❌ Không lưu được file. Kiểm tra dung lượng ổ đĩa và quyền ghi thư mục `music/`.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"✅ Đã lưu **{destination.name}** vào kho nhạc. Hiện có **{len(list_audio_files())}** file audio. "
        "Mở `/menu` rồi chọn **Chọn file & phát lặp** để phát.",
        ephemeral=True,
    )


@bot.tree.command(
    name="list_audio",
    description="Xem các file nhạc đang lưu trong kho của bot",
)
@app_commands.guild_only()
async def list_audio(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    files = list_audio_files()
    if not files:
        await interaction.response.send_message(
            "Kho nhạc đang trống. Dùng `/upload_audio` để tải file từ máy lên.",
            ephemeral=True,
        )
        return
    lines = [f"• `{path.name}` — {path.stat().st_size / (1024 * 1024):.1f} MB" for path in files]
    text = "\n".join(lines)
    # Keep within Discord's message size limit.
    if len(text) > 1800:
        text = text[:1800] + "\n… danh sách quá dài, chỉ hiển thị một phần."
    await interaction.response.send_message(
        f"🎵 **Kho nhạc: {len(files)} file**\n{text}", ephemeral=True
    )


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.guild is None:
        return
    # Keep any prefix-command processing functional.
    await bot.process_commands(message)
    if not chat_ai_enabled or not chat_channel_id or message.channel.id != chat_channel_id:
        return
    if gemini_client is None or bot.user is None:
        return
    # Only answer messages that explicitly mention this bot while CHAT AI is enabled.
    if bot.user not in message.mentions:
        return
    # Remove this bot's mention so Gemini receives only the user's actual question.
    content = (message.content or "").strip()
    content = content.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "").strip()
    # Ignore a mention-only message with no question text.
    if not content:
        return
    async with message.channel.typing():
        try:
            key = ("channel", message.channel.id, message.author.id)
            answer = await generate_ai_reply(key, content)
            await send_long_reply(message.channel, answer, reply_to=message)
        except Exception as exc:
            log.exception("CHAT AI failed in channel %s", message.channel.id)
            safe_error = "❌ CHAT AI gặp lỗi. Kiểm tra API key, tên model và log của bot."
            if "GEMINI_API_KEY" in str(exc):
                safe_error = "❌ Chưa cấu hình GEMINI_API_KEY trong Environment Variables."
            elif "model" in str(exc).lower() and ("not found" in str(exc).lower() or "does not exist" in str(exc).lower()):
                safe_error = f"❌ Model `{GEMINI_MODEL}` không khả dụng cho API key này. Hãy đặt GEMINI_MODEL thành model được Google AI Studio cấp quyền."
            await message.reply(safe_error, mention_author=False)


@bot.tree.command(name="chat", description="Trò chuyện riêng với Chat AI")
@app_commands.describe(message="Nội dung muốn hỏi AI")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 4.0)
async def chat_command(interaction: discord.Interaction, message: str):
    if gemini_client is None:
        await interaction.response.send_message(
            "❌ Admin chưa cấu hình `GEMINI_API_KEY` trên hosting.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    key = ("slash", interaction.guild_id or 0, interaction.user.id)
    try:
        answer = await generate_ai_reply(key, message)
        chunks = [answer[i:i+1900] for i in range(0, len(answer), 1900)] or ["(Không có nội dung trả lời)"]
        await interaction.followup.send(chunks[0], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    except Exception as exc:
        log.exception("/chat failed")
        message_out = "❌ CHAT AI gặp lỗi. Kiểm tra API key, model và log hosting."
        if "model" in str(exc).lower() and ("not found" in str(exc).lower() or "does not exist" in str(exc).lower()):
            message_out = f"❌ Model `{GEMINI_MODEL}` không khả dụng. Đặt GEMINI_MODEL thành model được Google AI Studio cấp quyền."
        await interaction.followup.send(message_out, ephemeral=True)


@bot.tree.command(name="chat_clear", description="Xóa lịch sử CHAT AI của chính mày")
@app_commands.guild_only()
async def chat_clear_command(interaction: discord.Interaction):
    uid = interaction.user.id
    gid = interaction.guild_id or 0
    removed = 0
    for key in list(chat_histories):
        if key[2] == uid and (key[0] == "slash" and key[1] == gid or key[0] == "channel"):
            chat_histories.pop(key, None)
            removed += 1
    await interaction.response.send_message(
        f"🧹 Đã xóa {removed} lịch sử CHAT AI của mày trong bộ nhớ hiện tại.", ephemeral=True
    )


if not TOKEN:

    raise RuntimeError("Thiếu DISCORD_BOT_TOKEN trong file .env")



if not ADMIN_IDS:

    log.warning(

        "BOT_ADMIN_IDS chưa được cấu hình. "

        "Chỉ thành viên có quyền Administrator của server được điều khiển."

    )



bot.run(TOKEN)