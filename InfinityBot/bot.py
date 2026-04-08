import os
import re
import time
import sqlite3
import datetime
import aiohttp
import pytz
import discord
from discord import app_commands
from discord.ext import commands, tasks
from collections import deque, defaultdict
from dotenv import load_dotenv

LOG_CHANNEL_ID = 1489604016345317437
WELCOME_CHANNEL_ID = 1489608520478363718
REMINDER_CHANNEL_ID = 1489727679744839951
AUTOMOD_STRIKE_RESET_SECONDS = 43200
AUTOMOD_TIMEOUT_MINUTES = 10
AUTOMOD_EXEMPT_WORDS = {"omg", "lol", "lmao", "lmfao"}
AUTOMOD_DEFAULT_BAD_WORDS = {
    "fuck", "fucking", "fucked", "shit", "shitty", "bitch", "bitches", "asshole", "asshat",
    "bastard", "slut", "whore", "nigga", "nigger", "retard", "cunt", "dick", "pussy",
    "motherfucker", "mf", "stfu", "idiot", "dumbass", "jackass", "dipshit", "bullshit",
    "horseshit", "wanker", "twat", "prick", "scumbag", "pieceofshit", "fk", "fck", "fkn",
    "fuk", "fukin", "fuking", "biatch", "b1tch", "sh1t", "a55hole", "killyourself", "kys",
    "faggot", "fag", "cock", "douche", "douchebag", "cum", "jerkoff", "motherfucking",
    "sonofabitch", "sob", "arsehole", "bloodyhell", "wtf", "bs", "damn", "goddamn"
}

db = sqlite3.connect('infinity_database.db')
cursor = db.cursor()

cursor.execute('''CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    msgs INTEGER DEFAULT 0,
    vc_seconds INTEGER DEFAULT 0,
    xp INTEGER DEFAULT 0,
    lvl INTEGER DEFAULT 1,
    strikes INTEGER DEFAULT 0,
    last_strike INTEGER DEFAULT 0,
    bio TEXT DEFAULT ""
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS autoresponders (
    trigger TEXT PRIMARY KEY,
    response TEXT
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS channel_messages (
    channel_id INTEGER PRIMARY KEY,
    msgs INTEGER DEFAULT 0
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS voice_channel_stats (
    channel_id INTEGER,
    user_id INTEGER,
    seconds INTEGER DEFAULT 0,
    PRIMARY KEY(channel_id, user_id)
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT,
    created_at INTEGER DEFAULT (strftime('%s','now'))
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS automod_strikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS automod_words (
    word TEXT PRIMARY KEY
)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS invite_joins (
    invited_user_id INTEGER PRIMARY KEY,
    inviter_user_id INTEGER,
    joined_at INTEGER NOT NULL
)''')
db.commit()

def ensure_column(table, column, definition):
    cursor.execute(f"PRAGMA table_info({table})")
    if column not in [row[1] for row in cursor.fetchall()]:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        db.commit()

ensure_column("users", "last_strike", "INTEGER DEFAULT 0")
ensure_column("users", "bio", "TEXT DEFAULT ''")

def parse_duration(duration_str: str) -> int:
    if not duration_str:
        return 600
    total = 0
    duration_str = duration_str.lower().strip()
    matches = re.findall(r'(\d+)\s*(d|h|m)', duration_str)
    for value, unit in matches:
        value = int(value)
        if unit == 'd':
            total += value * 86400
        elif unit == 'h':
            total += value * 3600
        elif unit == 'm':
            total += value * 60
    if total == 0 and duration_str.isdigit():
        total = int(duration_str) * 60
    return total or 600

def format_vc(seconds: int) -> str:
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"

def xp_for_next_level(level: int) -> int:
    return max(100, level * 100)

def is_allowed_link(message: discord.Message) -> bool:
    content = message.content.lower()
    if not re.search(r'https?://', content):
        return True
    allowed = ['.gif', 'tenor.com', 'giphy.com', 'media.giphy.com']
    if any(x in content for x in allowed):
        return True
    for attachment in message.attachments:
        if attachment.content_type and 'gif' in attachment.content_type:
            return True
    return False

def contains_blocked_word(content: str) -> str | None:
    bad_words = AUTOMOD_DEFAULT_BAD_WORDS | AUTOMOD_CUSTOM_WORDS
    words = re.findall(r"[a-zA-Z']+", content.lower())
    for word in words:
        if word in AUTOMOD_EXEMPT_WORDS:
            continue
        if word in bad_words:
            return word
    return None

def strip_html(raw_text: str) -> str:
    return re.sub(r"<[^>]+>", "", raw_text or "").strip()

def get_hadith_api_key() -> str:
    # Handle accidental quotes/spaces in .env values.
    return (os.getenv("HADITH_API_KEY", "").strip().strip("'").strip('"'))

def find_first_text(payload, candidate_keys):
    if isinstance(payload, dict):
        for key in candidate_keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in payload.values():
            found = find_first_text(value, candidate_keys)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = find_first_text(item, candidate_keys)
            if found:
                return found
    return ""

def build_brief_explanation(english_text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (english_text or "")).strip()
    if not cleaned:
        return "Abridged explanation unavailable for this hadith."
    # Simple non-fatwa summary fallback when provider has no explanation field.
    first_sentence = re.split(r"(?<=[.!?])\s+", cleaned)[0][:450]
    return (
        "Brief explanation (fallback): This hadith highlights the following guidance: "
        f"{first_sentence}"
    )

def get_autoresponders():
    cursor.execute("SELECT trigger, response FROM autoresponders")
    return dict(cursor.fetchall())

AUTORESPONDERS = get_autoresponders()

def get_automod_words():
    cursor.execute("SELECT word FROM automod_words")
    return {row[0] for row in cursor.fetchall()}

AUTOMOD_CUSTOM_WORDS = get_automod_words()

async def apply_automod_strike(message: discord.Message, violation_label: str):
    now_ts = int(time.time())
    cutoff = now_ts - AUTOMOD_STRIKE_RESET_SECONDS
    cursor.execute("DELETE FROM automod_strikes WHERE created_at < ?", (cutoff,))
    cursor.execute("INSERT INTO automod_strikes (user_id, created_at) VALUES (?, ?)", (message.author.id, now_ts))
    cursor.execute(
        "INSERT INTO users (id, strikes, last_strike) VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET strikes = ?, last_strike = ?",
        (message.author.id, 0, now_ts, 0, now_ts)
    )
    cursor.execute("SELECT COUNT(*) FROM automod_strikes WHERE user_id = ? AND created_at >= ?", (message.author.id, cutoff))
    strikes = cursor.fetchone()[0]
    db.commit()

    try:
        await message.delete()
    except discord.Forbidden:
        pass

    display_strikes = min(strikes, 3)
    try:
        await message.author.send(f"watch your language [{display_strikes}/3]")
    except discord.Forbidden:
        pass

    log = bot.get_channel(LOG_CHANNEL_ID)
    if log:
        await log.send(
            f"⚠️ Automod deleted `{violation_label}` from {message.author} in <#{message.channel.id}>.\n"
            f"Strike {display_strikes}/3.\nContent: {message.content}"
        )

    if strikes >= 3:
        # Always reset strike window at 3/3, even if timeout action fails.
        cursor.execute("DELETE FROM automod_strikes WHERE user_id = ?", (message.author.id,))
        cursor.execute("UPDATE users SET strikes = 0, last_strike = 0 WHERE id = ?", (message.author.id,))
        db.commit()
        timeout_applied = True
        timeout_error = ""
        member = message.guild.get_member(message.author.id) if message.guild else None
        if member is None and message.guild is not None:
            try:
                member = await message.guild.fetch_member(message.author.id)
            except discord.HTTPException:
                member = None

        if member is None:
            timeout_applied = False
            timeout_error = "Could not resolve guild member."
        elif member.guild_permissions.administrator:
            timeout_applied = False
            timeout_error = "Target has Administrator permission and cannot be timed out."
        elif message.guild and message.guild.me and message.guild.me.top_role <= member.top_role:
            timeout_applied = False
            timeout_error = "Bot role is not above target role."

        try:
            if timeout_applied and member is not None:
                until = discord.utils.utcnow() + datetime.timedelta(minutes=AUTOMOD_TIMEOUT_MINUTES)
                try:
                    await member.timeout(until, reason="Automod strike limit")
                except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
                    # Fallback path for timeout in case primary helper fails.
                    await member.edit(timed_out_until=until, reason="Automod strike limit")
        except (discord.Forbidden, discord.HTTPException, TypeError, ValueError) as exc:
            timeout_applied = False
            timeout_error = str(exc)[:500]

        if log:
            if timeout_applied:
                await log.send(f"⛔ {message.author} timed out for {AUTOMOD_TIMEOUT_MINUTES} minutes (3 automod strikes).")
            else:
                await log.send(
                    f"⚠️ {message.author} hit 3/3 and strikes were reset, "
                    f"but timeout failed. Error: {timeout_error or 'Missing permissions/role hierarchy.'}"
                )

HADITH_BOOKS = {
    "bukhari": "Sahih al-Bukhari",
    "muslim": "Sahih Muslim",
    "tirmidhi": "Jami` at-Tirmidhi",
    "abu_dawood": "Sunan Abi Dawood",
    "nasai": "Sunan an-Nasa'i",
    "ibn_majah": "Sunan Ibn Majah"
}

HADITH_API_BOOK_QUERY = {
    "bukhari": "sahih-bukhari",
    "muslim": "sahih-muslim",
    "tirmidhi": "al-tirmidhi",
    "abu_dawood": "abu-dawood",
    "nasai": "sunan-nasai",
    "ibn_majah": "ibn-e-majah",
}

HADITH_FALLBACK_BOOK_QUERY = {
    "bukhari": "bukhari",
    "muslim": "muslim",
    "tirmidhi": "tirmidhi",
    "abu_dawood": "abudawud",
    "nasai": "nasai",
    "ibn_majah": "ibnmajah",
}

HADITH_CHOICES = [
    app_commands.Choice(name="Sahih al-Bukhari", value="bukhari"),
    app_commands.Choice(name="Sahih Muslim", value="muslim"),
    app_commands.Choice(name="Jami'at-Tirmidhi", value="tirmidhi"),
    app_commands.Choice(name="Sunan Abi Dawood", value="abu_dawood"),
    app_commands.Choice(name="Sunan an-Nasa'i", value="nasai"),
    app_commands.Choice(name="Sunan Ibn Majah", value="ibn_majah"),
]

class DhikrView(discord.ui.View):
    @discord.ui.button(label="Start Dhikr", style=discord.ButtonStyle.primary, emoji="📿")
    async def dhikr_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "🕋 Mini Dhikr:\n"
            "• 10 × سُبْحَانَ ٱللَّٰهِ - SubhanAllah\n"
            "• 10 × ٱلْحَمْدُ لِلَّٰهِ - Alhamdulillah\n"
            "• 10 × ٱللَّٰهُ أَكْبَرُ - Allahu Akbar\n"
            "• 10 × صَلَّى ٱللَّٰهِ عَلَيْهِ وَسَلَّمَ - Salawat\n\n"
            "آخِرَ آيَتَيْنِ مِنْ البَقَرَة (Last two verses of Al-Baqarah):\n"
            "آمَنَ ٱلرَّسُولُ بِمَا أُنزِلَ إِلَيْهِ مِنْ رَبِّهِ وَالْمُؤْمِنُونَ ۚ كُلٌّ آمَنَ بِاللَّهِ وَمَلَائِكَتِهِ وَكُتُبِهِ وَرُسُلِهِ لَا نُفَرِّقُ بَيْنَ أَحَدٍ مِّن رُّسُلِهِ ۚ وَقَالُوا سَمِعْنَا وَأَطَعْنَا ۖ غُفْرَانَكَ رَبَّنَا وَإِلَيْكَ الْمَصِيرُ\n"
            "لَا يُكَلِّفُ اللَّهُ نَفْسًا إِلَّا وُسْعَهَا ۚ لَهَا مَا كَسَبَتْ وَعَلَيْهَا مَا اكْتَسَبَتْ ۗ رَبَّنَا لَا تُؤَاخِذْنَا إِن نَّسِينَآ أَوْ أَخْطَأْنَا رَبَّنَا وَلَا تَحْمِلْ عَلَيْنَا إِصْرًا كَمَا حَمَلْتَهُ عَلَى الَّذِينَ مِن قَبْلِنَا رَبَّنَا وَلَا تُحَمِّلْنَا مَا لَا طَاقَةَ لَنَا بِهِ ۖ وَاعْفُ عَنَّا وَاغْفِرْ لَنَا وَارْحَمْنَا ۚ أَنتَ مَوْلَانَا فَانصُرْنَا عَلَى الْقَوْمِ الْكَافِرِينَ\n\n"
            "أَشْهَدُ أَنْ لَا إِلَهَ إِلَّا ٱللَّٰهُ وَأَشْهَدُ أَنَّ مُحَمَّدًا رَسُولُ ٱللَّٰهِ (Shahada)\n\n"
            "Mini Dhikr:\n"
            "• 10× SubhanAllah\n"
            "• 10× Alhamdulillah\n"
            "• 10× Allahu Akbar\n"
            "• 10× Salawat\n"
            "• Last two verses of Al-Baqarah\n"
            "• Shahada",
            ephemeral=True
        )

class HelpCategorySelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="Overview", value="overview", emoji="📘"),
            discord.SelectOption(label="Moderation", value="moderation", emoji="🛡️"),
            discord.SelectOption(label="Islamic", value="islamic", emoji="🕋"),
            discord.SelectOption(label="Profiles & Stats", value="stats", emoji="📊"),
            discord.SelectOption(label="AFK & Autoresponder", value="utility", emoji="⚙️"),
        ]
        super().__init__(placeholder="Choose a help category...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        category = self.values[0]
        embed = build_help_embed(category)
        await interaction.response.edit_message(embed=embed, view=self.view)

class HelpView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(HelpCategorySelect())

    @discord.ui.button(label="Overview", style=discord.ButtonStyle.primary, emoji="🏠")
    async def overview_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=build_help_embed("overview"), view=self)

    @discord.ui.button(label="Moderation", style=discord.ButtonStyle.secondary, emoji="🛡️")
    async def mod_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=build_help_embed("moderation"), view=self)

    @discord.ui.button(label="Islamic", style=discord.ButtonStyle.secondary, emoji="🕋")
    async def islamic_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=build_help_embed("islamic"), view=self)

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.secondary, emoji="📊")
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=build_help_embed("stats"), view=self)

def build_help_embed(category: str = "overview") -> discord.Embed:
    embed = discord.Embed(color=discord.Color.teal())
    embed.set_footer(text="Infinity • Interactive help")

    if category == "moderation":
        embed.title = "Infinity Help • Moderation"
        embed.description = "Moderation and safety commands."
        embed.add_field(
            name="Commands",
            value=(
                "`/ban user reason`\n"
                "`/unban user_id`\n"
                "`/timeout user duration reason`\n"
                "`/untimeout user`\n"
                "`/purge amount`\n"
                "`/snipe [index]`\n"
                "`/snipeid message_id`"
            ),
            inline=False
        )
        embed.add_field(
            name="Examples",
            value=(
                "`/timeout @user 2h spam`\n"
                "`/purge 25`\n"
                "`/snipeid 123456789012345678`"
            ),
            inline=False
        )
        return embed

    if category == "islamic":
        embed.title = "Infinity Help • Islamic"
        embed.description = "Quran, hadith, and dhikr features."
        embed.add_field(
            name="Commands",
            value=(
                "`/quran surah verse tafsir`\n"
                "`/hadith book number tafsir`\n"
                "`/dhikr`"
            ),
            inline=False
        )
        embed.add_field(
            name="Examples",
            value=(
                "`/quran 2 255 abridged`\n"
                "`/hadith bukhari 5517`\n"
                "`/hadith muslim 1 abridged`"
            ),
            inline=False
        )
        embed.add_field(
            name="Auto Dhikr Reminder",
            value="Sent at 12am, 6am, 12pm, 6pm KSA in the reminders channel.",
            inline=False
        )
        return embed

    if category == "stats":
        embed.title = "Infinity Help • Profiles & Stats"
        embed.description = "User and server activity tracking."
        embed.add_field(
            name="Commands",
            value=(
                "`/profile [member]`\n"
                "`/mystats`\n"
                "`/stats`\n"
                "`/serverstats`\n"
                "`/rank [member]`\n"
                "`/bio text`"
            ),
            inline=False
        )
        embed.add_field(
            name="Notes",
            value="`/rank` includes XP progress, server rank, messages, and VC time.",
            inline=False
        )
        return embed

    if category == "utility":
        embed.title = "Infinity Help • AFK & Autoresponder"
        embed.description = "AFK tools and automatic replies."
        embed.add_field(
            name="Commands",
            value=(
                "`/afk [reason]`\n"
                "`/auto responder add trigger response`\n"
                "`/auto responder remove trigger`\n"
                "`/auto responder list`"
            ),
            inline=False
        )
        embed.add_field(
            name="Example",
            value="`/auto responder add salawat ﷺ`",
            inline=False
        )
        return embed

    embed.title = "Infinity Help • Overview"
    embed.description = (
        "Use the dropdown or buttons below to open each command category.\n\n"
        "Main areas:\n"
        "• Moderation\n"
        "• Islamic\n"
        "• Profiles & Stats\n"
        "• AFK & Autoresponder"
    )
    embed.add_field(
        name="Quick Start",
        value=(
            "`/help` → browse all commands\n"
            "`/rank` → your rank card\n"
            "`/hadith bukhari 5517` → fetch hadith"
        ),
        inline=False
    )
    return embed

class MyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.all()
        super().__init__(command_prefix="!", intents=intents)
        self.afk_users = {}
        self.vc_track = {}
        self.snipe_history = defaultdict(lambda: deque(maxlen=5))
        self.last_dhikr_sent = None
        self.invite_cache = {}

    async def setup_hook(self):
        self.dhikr_scheduler.start()

    async def refresh_invite_cache(self, guild: discord.Guild):
        try:
            invites = await guild.invites()
        except (discord.Forbidden, discord.HTTPException):
            return
        self.invite_cache[guild.id] = {inv.code: inv.uses for inv in invites}

    @tasks.loop(minutes=1)
    async def dhikr_scheduler(self):
        ksa_tz = pytz.timezone('Asia/Riyadh')
        now_ksa = datetime.datetime.now(ksa_tz)
        trigger_time = now_ksa.strftime("%H:%M")
        if trigger_time in ["00:00", "06:00", "12:00", "18:00"]:
            current_slot = now_ksa.strftime("%Y-%m-%d %H:%M")
            if self.last_dhikr_sent == current_slot:
                return
            channel = self.get_channel(REMINDER_CHANNEL_ID)
            if channel:
                embed = discord.Embed(title="📿 Adhkar Reminder", color=discord.Color.gold())
                embed.description = (
                    "**تذكير بالأذكار / Dhikr Reminder**\n\n"
                    "• 33 × سُبْحَانَ ٱللَّٰهِ — 33 × SubhanAllah\n"
                    "• 33 × ٱلْحَمْدُ لِلَّٰهِ — 33 × Alhamdulillah\n"
                    "• 33 × ٱللَّٰهُ أَكْبَرُ — 33 × Allahu Akbar\n"
                    "• 33 × صَلِّ عَلَى النَّبِيِّ ﷺ — 33 × Salawat\n"
                    "• 33 × سُبْحَانَ اللَّهِ وَبِحَمْدِهِ سُبْحَانَ اللَّهِ الْعَظِيمِ — 33 × SubhanAllahi wa bihamdihi SubhanAllah al-Adheem\n\n"
                    "**اقرأ أيضًا / Also recite:**\n"
                    "• الإخلاص + الفلق + الناس (Three final surahs)\n"
                    "• آية الكرسي (Ayat al-Kursi)\n\n"
                    "اللَّهُمَّ إِنِّي أَسْأَلُكَ الْجَنَّةَ (3×)\n"
                    "O Allah, I ask You for Paradise. (3x)\n\n"
                    "اللَّهُمَّ أَجِرْنِي مِنَ النَّارِ (3×)\n"
                    "O Allah, protect me from the Fire. (3x)\n\n"
                    "اللَّهُمَّ اغْفِرْ لِلْمُسْلِمِينَ وَالْمُسْلِمَاتِ وَالْمُؤْمِنِينَ وَالْمُؤْمِنَاتِ، الْأَحْيَاءِ مِنْهُمْ وَالْأَمْوَاتِ\n"
                    "O Allah, forgive the Muslim men and Muslim women, the believing men and believing women, the living among them and the dead.\n\n"
                    "لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ\n"
                    "There is no god but Allah, alone, without partner. To Him belongs sovereignty and to Him belongs all praise, and He has power over all things.\n\n"
                    "رَبَّنَا آتِنَا فِي الدُّنْيَا حَسَنَةً وَفِي الْآخِرَةِ حَسَنَةً وَقِنَا عَذَابَ النَّارِ\n"
                    "Our Lord, give us in this world [that which is] good and in the Hereafter [that which is] good and protect us from the punishment of the Fire.\n\n"
                    "لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ... لَا حَوْلَ وَلَا قُوَّةَ إِلَّا بِاللَّهِ، سُبْحَانَ اللَّهِ وَالْحَمْدُ لِلَّهِ وَلَا إِلَهَ إِلَّا اللَّهُ وَاللَّهُ أَكْبَرُ\n"
                    "There is no god but Allah... There is no might nor power except with Allah. Glory be to Allah, praise be to Allah, there is no god but Allah, and Allah is the Greatest.\n\n"
                    "أَسْتَغْفِرُ اللَّهَ الَّذِي لَا إِلَهَ إِلَّا هُوَ الْحَيُّ الْقَيُّومُ وَأَتُوبُ إِلَيْهِ (3×)\n"
                    "Whoever says this 3 times seeking Allah's forgiveness, his sins will be forgiven."
                )
                await channel.send(embed=embed)
                self.last_dhikr_sent = current_slot

bot = MyBot()

auto_group = app_commands.Group(name="auto", description="Auto responder commands")
responder_group = app_commands.Group(name="responder", description="Manage autoresponders")
automod_group = app_commands.Group(name="automod", description="Automod word management")

@responder_group.command(name="add", description="Add an autoresponder trigger")
@app_commands.checks.has_permissions(manage_messages=True)
async def autoresponder_add(interaction: discord.Interaction, trigger: str, response: str):
    cursor.execute("INSERT OR REPLACE INTO autoresponders (trigger, response) VALUES (?, ?)", (trigger.lower(), response))
    db.commit()
    AUTORESPONDERS[trigger.lower()] = response
    await interaction.response.send_message(f"✅ Autoresponder set for `{trigger}`", ephemeral=True)

@responder_group.command(name="remove", description="Remove an autoresponder trigger")
@app_commands.checks.has_permissions(manage_messages=True)
async def autoresponder_remove(interaction: discord.Interaction, trigger: str):
    cursor.execute("DELETE FROM autoresponders WHERE trigger = ?", (trigger.lower(),))
    db.commit()
    AUTORESPONDERS.pop(trigger.lower(), None)
    await interaction.response.send_message(f"✅ Removed autoresponder for `{trigger}`", ephemeral=True)

@responder_group.command(name="list", description="List autoresponders")
async def autoresponder_list(interaction: discord.Interaction):
    cursor.execute("SELECT trigger FROM autoresponders")
    rows = cursor.fetchall()
    text = "\n".join(r[0] for r in rows) or "No autoresponders set."
    await interaction.response.send_message(f"📜 Autoresponders:\n{text}", ephemeral=True)

auto_group.add_command(responder_group)
bot.tree.add_command(auto_group)
bot.tree.add_command(automod_group)

@automod_group.command(name="addword", description="Add a blocked word to automod")
@app_commands.checks.has_permissions(manage_messages=True)
async def automod_addword(interaction: discord.Interaction, word: str):
    cleaned = re.sub(r"[^a-zA-Z']", "", word.lower()).strip()
    if not cleaned:
        return await interaction.response.send_message("❌ Invalid word.", ephemeral=True)
    if cleaned in AUTOMOD_EXEMPT_WORDS:
        return await interaction.response.send_message("❌ That word is exempt and cannot be blocked.", ephemeral=True)
    if cleaned in AUTOMOD_DEFAULT_BAD_WORDS or cleaned in AUTOMOD_CUSTOM_WORDS:
        return await interaction.response.send_message(f"ℹ️ `{cleaned}` is already blocked.", ephemeral=True)
    cursor.execute("INSERT OR IGNORE INTO automod_words (word) VALUES (?)", (cleaned,))
    db.commit()
    AUTOMOD_CUSTOM_WORDS.add(cleaned)
    await interaction.response.send_message(f"✅ Added `{cleaned}` to automod blocked words.", ephemeral=True)

@automod_group.command(name="removeword", description="Remove a custom blocked word from automod")
@app_commands.checks.has_permissions(manage_messages=True)
async def automod_removeword(interaction: discord.Interaction, word: str):
    cleaned = re.sub(r"[^a-zA-Z']", "", word.lower()).strip()
    if not cleaned:
        return await interaction.response.send_message("❌ Invalid word.", ephemeral=True)
    if cleaned in AUTOMOD_DEFAULT_BAD_WORDS:
        return await interaction.response.send_message("❌ Default blocked words cannot be removed.", ephemeral=True)
    cursor.execute("DELETE FROM automod_words WHERE word = ?", (cleaned,))
    db.commit()
    AUTOMOD_CUSTOM_WORDS.discard(cleaned)
    await interaction.response.send_message(f"✅ Removed `{cleaned}` from custom blocked words.", ephemeral=True)

@automod_group.command(name="listwords", description="List blocked words in automod")
@app_commands.checks.has_permissions(manage_messages=True)
async def automod_listwords(interaction: discord.Interaction):
    defaults = ", ".join(sorted(AUTOMOD_DEFAULT_BAD_WORDS))
    custom = ", ".join(sorted(AUTOMOD_CUSTOM_WORDS)) or "None"
    embed = discord.Embed(title="Automod Blocked Words", color=discord.Color.orange())
    embed.add_field(name="Default", value=defaults[:1024], inline=False)
    embed.add_field(name="Custom", value=custom[:1024], inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    await interaction.response.defer(ephemeral=True)
    await member.ban(reason=reason)
    await interaction.followup.send(f"✅ {member} has been banned. Reason: {reason}")

@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str):
    await interaction.response.defer(ephemeral=True)
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user)
        await interaction.followup.send(f"✅ {user} has been unbanned.")
    except Exception as e:
        await interaction.followup.send(f"❌ Could not unban user: {e}")

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member, duration: str = None, reason: str = "No reason provided"):
    await interaction.response.defer(ephemeral=True)
    seconds = parse_duration(duration)
    try:
        await member.timeout(discord.utils.utcnow() + datetime.timedelta(seconds=seconds), reason=reason)
        await interaction.followup.send(f"⏱️ {member} has been timed out for {seconds // 60} minutes. Reason: {reason}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"❌ Could not timeout {member}. Error: {exc}", ephemeral=True)

@bot.tree.command(name="untimeout", description="Remove timeout from a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer(ephemeral=True)
    try:
        await member.timeout(None)
        await interaction.followup.send(f"✅ {member} is no longer timed out.")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"❌ Could not remove timeout from {member}. Error: {exc}", ephemeral=True)

@bot.tree.command(name="modcheck", description="Check bot moderation permissions and role hierarchy")
@app_commands.checks.has_permissions(manage_guild=True)
async def modcheck(interaction: discord.Interaction, member: discord.Member = None):
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message("❌ This command can only be used in a server.", ephemeral=True)
    me = guild.me or guild.get_member(bot.user.id)
    target = member or interaction.user
    if me is None:
        return await interaction.response.send_message("❌ Could not resolve bot member in this server.", ephemeral=True)

    perms = me.guild_permissions
    can_moderate = perms.moderate_members
    can_view = perms.view_channel
    can_send = perms.send_messages
    role_ok = me.top_role > target.top_role
    admin_target = target.guild_permissions.administrator

    embed = discord.Embed(title="Moderation Check", color=discord.Color.orange())
    embed.add_field(name="Bot has Moderate Members", value="✅" if can_moderate else "❌", inline=True)
    embed.add_field(name="Bot can View/Send", value="✅" if (can_view and can_send) else "❌", inline=True)
    embed.add_field(name="Bot role above target", value="✅" if role_ok else "❌", inline=True)
    embed.add_field(name="Target is Admin", value="✅" if admin_target else "❌", inline=True)
    embed.add_field(name="Bot Top Role", value=me.top_role.mention, inline=True)
    embed.add_field(name="Target Top Role", value=target.top_role.mention, inline=True)
    embed.set_footer(text="Timeout requires Moderate Members and bot role above target; admins cannot be timed out.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="profile", description="View a member's profile")
async def profile(interaction: discord.Interaction, member: discord.Member = None):
    target = member or interaction.user
    cursor.execute("SELECT msgs, vc_seconds, lvl, xp, bio FROM users WHERE id = ?", (target.id,))
    data = cursor.fetchone() or (0, 0, 1, 0, "")
    embed = discord.Embed(title=f"📊 {target.display_name}'s Profile", color=discord.Color.blue())
    embed.add_field(name="Messages", value=data[0])
    embed.add_field(name="VC Time", value=format_vc(data[1]))
    embed.add_field(name="Level", value=f"Lvl {data[2]} ({data[3]} XP)")
    embed.add_field(name="Joined", value=target.joined_at.strftime("%Y-%m-%d") if target.joined_at else "N/A")
    embed.add_field(name="Bio", value=data[4] or "No bio set", inline=False)
    embed.set_thumbnail(url=target.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="mystats", description="View your own stats")
async def mystats(interaction: discord.Interaction):
    await profile(interaction, interaction.user)

@bot.tree.command(name="rank", description="Show your or another member's rank")
async def rank(interaction: discord.Interaction, member: discord.Member = None):
    target = member or interaction.user
    cursor.execute("SELECT msgs, vc_seconds, xp, lvl FROM users WHERE id = ?", (target.id,))
    msgs, vc_seconds, xp, lvl = cursor.fetchone() or (0, 0, 0, 1)
    cursor.execute("SELECT COUNT(*) FROM users WHERE xp > ?", (xp,))
    rank_position = cursor.fetchone()[0] + 1
    level_goal = xp_for_next_level(lvl)
    progress_xp = xp % level_goal
    bar_size = 12
    filled = int((progress_xp / level_goal) * bar_size) if level_goal else 0
    progress_bar = "█" * filled + "░" * (bar_size - filled)

    embed = discord.Embed(title=f"🏅 Rank Card • {target.display_name}", color=discord.Color.blurple())
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="Server Rank", value=f"#{rank_position}", inline=True)
    embed.add_field(name="Level", value=f"{lvl}", inline=True)
    embed.add_field(name="Total XP", value=f"{xp}", inline=True)
    embed.add_field(name="Level Progress", value=f"`{progress_bar}`\n{progress_xp}/{level_goal} XP", inline=False)
    embed.add_field(name="Messages", value=str(msgs), inline=True)
    embed.add_field(name="VC Time", value=format_vc(vc_seconds), inline=True)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="help", description="Show Infinity bot commands and usage")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_help_embed("overview"), view=HelpView(), ephemeral=True)

@bot.tree.command(name="purge", description="Delete a number of messages from this channel")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(interaction: discord.Interaction, amount: int):
    await interaction.response.defer(ephemeral=True)
    if amount < 1 or amount > 100:
        return await interaction.followup.send("❌ Amount must be between 1 and 100.", ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    interaction.channel.last_purge = time.time()
    await interaction.followup.send(f"🧹 Deleted {len(deleted)} message(s).", ephemeral=True)

@bot.tree.command(name="stats", description="View server statistics")
async def stats(interaction: discord.Interaction):
    cursor.execute("SELECT SUM(msgs), SUM(vc_seconds) FROM users")
    total_msgs, total_vc = cursor.fetchone() or (0, 0)
    cursor.execute("SELECT channel_id, msgs FROM channel_messages ORDER BY msgs DESC LIMIT 3")
    top_channels = cursor.fetchall()
    cursor.execute("SELECT user_id, SUM(seconds) FROM voice_channel_stats GROUP BY user_id ORDER BY SUM(seconds) DESC LIMIT 3")
    top_voice_members = cursor.fetchall()
    cursor.execute("SELECT channel_id, SUM(seconds) FROM voice_channel_stats GROUP BY channel_id ORDER BY SUM(seconds) DESC LIMIT 3")
    top_voice_channels = cursor.fetchall()
    embed = discord.Embed(title="📈 Server Stats", color=discord.Color.purple())
    embed.add_field(name="Total Messages", value=total_msgs or 0)
    embed.add_field(name="Total VC Time", value=format_vc(total_vc or 0))
    embed.add_field(name="Top Channels", value="\n".join(f"<#{row[0]}>: {row[1]}" for row in top_channels) or "No data")
    embed.add_field(name="Top VC Members", value="\n".join(f"<@{row[0]}>: {format_vc(row[1])}" for row in top_voice_members) or "No data")
    embed.add_field(name="Top VC Channels", value="\n".join(f"<#{row[0]}>: {format_vc(row[1])}" for row in top_voice_channels) or "No data", inline=False)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="serverstats", description="View server statistics (alias)")
async def serverstats(interaction: discord.Interaction):
    await stats(interaction)

@bot.tree.command(name="invites", description="See how many users were invited by a member")
async def invites(interaction: discord.Interaction, member: discord.Member = None):
    target = member or interaction.user
    cursor.execute("SELECT COUNT(*) FROM invite_joins WHERE inviter_user_id = ?", (target.id,))
    total = cursor.fetchone()[0] or 0
    cursor.execute(
        "SELECT invited_user_id, joined_at FROM invite_joins WHERE inviter_user_id = ? ORDER BY joined_at DESC LIMIT 5",
        (target.id,)
    )
    rows = cursor.fetchall()
    recent = "\n".join(
        f"<@{uid}> • <t:{ts}:R>" for uid, ts in rows
    ) or "No invite records yet."
    embed = discord.Embed(title=f"Invites • {target.display_name}", color=discord.Color.green())
    embed.add_field(name="Total Invited", value=str(total), inline=False)
    embed.add_field(name="Recent Joins", value=recent[:1024], inline=False)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="quran", description="Get a Quran verse in Arabic and English")
@app_commands.choices(tafsir=[
    app_commands.Choice(name="None", value="none"),
    app_commands.Choice(name="Abridged Tafsir", value="abridged")
])
async def quran(interaction: discord.Interaction, surah: int, verse: int, tafsir: str = "none"):
    await interaction.response.defer()
    url = f"https://api.alquran.cloud/v1/ayah/{surah}:{verse}/editions/quran-uthmani,en.sahih"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                return await interaction.followup.send("❌ Could not fetch the verse.")
            data = await resp.json()
    if len(data.get("data", [])) < 2:
        return await interaction.followup.send("❌ Unexpected Quran API response.")
    arabic = data["data"][0].get("text", "Unavailable")
    english = data["data"][1].get("text", "Unavailable")
    embed = discord.Embed(title=f"Quran {surah}:{verse}", color=discord.Color.teal())
    embed.add_field(name="Arabic", value=arabic[:1024], inline=False)
    embed.add_field(name="English", value=english[:1024], inline=False)
    if tafsir == "abridged":
        tafsir_text = ""
        async with aiohttp.ClientSession() as session:
            primary_url = f"https://api.alquran.cloud/v1/ayah/{surah}:{verse}/en.tafsir.jalalayn"
            async with session.get(primary_url) as tafsir_resp:
                if tafsir_resp.status == 200:
                    tafsir_payload = await tafsir_resp.json()
                    tafsir_text = tafsir_payload.get("data", {}).get("text", "")
            if not tafsir_text:
                fallback_url = f"https://api.quran.com/api/v4/tafsirs/169/verses/{surah}:{verse}"
                async with session.get(fallback_url) as fallback_resp:
                    if fallback_resp.status == 200:
                        fallback_data = await fallback_resp.json()
                        tafsir_items = fallback_data.get("tafsirs", [])
                        if tafsir_items:
                            tafsir_text = tafsir_items[0].get("text", "")
        tafsir_text = strip_html(tafsir_text)
        embed.add_field(
            name="Abridged Tafsir",
            value=(tafsir_text[:1024] if tafsir_text else "Abridged tafsir unavailable for this verse right now."),
            inline=False
        )
    await interaction.followup.send(embed=embed)

@bot.tree.command(name="hadith", description="Get a hadith from one of the 6 main books")
@app_commands.choices(
    book=HADITH_CHOICES,
    tafsir=[
        app_commands.Choice(name="None", value="none"),
        app_commands.Choice(name="Abridged Tafsir", value="abridged")
    ]
)
async def hadith(interaction: discord.Interaction, book: app_commands.Choice[str], number: int, tafsir: str = "none"):
    await interaction.response.defer()
    hadith_api_key = get_hadith_api_key()
    arabic = ""
    english = ""
    explanation_text = ""
    grade_text = ""

    # Primary source (key-based)
    if hadith_api_key:
        query_book = HADITH_API_BOOK_QUERY.get(book.value, book.value)
        url = (
            "https://www.hadithapi.com/public/api/hadiths/"
            f"?apiKey={hadith_api_key}&book={query_book}&hadithNumber={number}"
        )
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers={"Accept": "application/json"}) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    hadith_data = {}
                    if isinstance(data.get("hadiths"), dict):
                        hadiths_list = data["hadiths"].get("data", [])
                        if hadiths_list and isinstance(hadiths_list[0], dict):
                            hadith_data = hadiths_list[0]
                    if not hadith_data and isinstance(data.get("data"), list) and data["data"] and isinstance(data["data"][0], dict):
                        hadith_data = data["data"][0]
                    hadith_data = hadith_data or data.get("hadith", {}) or data.get("data", {}) or data
                    arabic = find_first_text(hadith_data, ["hadithArabic", "arabic", "arabicText", "textArabic", "ar"])
                    english = find_first_text(hadith_data, ["hadithEnglish", "body", "english", "englishText", "text", "en"])
                    explanation_text = find_first_text(hadith_data, ["commentary", "explanation", "tafsir", "explain"])
                    grade_text = find_first_text(hadith_data, ["status", "grade", "grading"])

    # Fallback source (no key), used when primary text is missing.
    if not arabic or not english:
        fallback_book = HADITH_FALLBACK_BOOK_QUERY.get(book.value)
        if fallback_book:
            eng_url = f"https://cdn.jsdelivr.net/gh/fawazahmed0/hadith-api@1/editions/eng-{fallback_book}/{number}.json"
            ara_url = f"https://cdn.jsdelivr.net/gh/fawazahmed0/hadith-api@1/editions/ara-{fallback_book}/{number}.json"
            async with aiohttp.ClientSession() as session:
                if not english:
                    async with session.get(eng_url) as eng_resp:
                        if eng_resp.status == 200:
                            eng_data = await eng_resp.json()
                            rows = eng_data.get("hadiths", [])
                            if rows and isinstance(rows[0], dict):
                                english = rows[0].get("text", "").strip()
                                if not grade_text:
                                    grades = rows[0].get("grades", [])
                                    if grades:
                                        grade_text = "Grades: " + ", ".join(str(g) for g in grades[:5])
                if not arabic:
                    async with session.get(ara_url) as ara_resp:
                        if ara_resp.status == 200:
                            ara_data = await ara_resp.json()
                            rows = ara_data.get("hadiths", [])
                            if rows and isinstance(rows[0], dict):
                                arabic = rows[0].get("text", "").strip()

    if not arabic:
        arabic = "Arabic text unavailable."
    if not english:
        english = "English text unavailable."
    if not explanation_text and english and english != "English text unavailable.":
        explanation_text = build_brief_explanation(english)
    if not grade_text:
        grade_text = "Grade unavailable."
    embed = discord.Embed(title=f"{HADITH_BOOKS[book.value]} #{number}", color=discord.Color.gold())
    embed.add_field(name="Arabic", value=arabic[:1024], inline=False)
    embed.add_field(name="English", value=english[:1024], inline=False)
    if tafsir == "abridged":
        embed.add_field(name="Hadith Grade", value=grade_text[:1024], inline=False)
        embed.add_field(name="Abridged Explanation", value=explanation_text[:1024], inline=False)
    await interaction.followup.send(embed=embed)

@bot.tree.command(name="dhikr", description="Get a mini dhikr routine with a button")
async def dhikr(interaction: discord.Interaction):
    await interaction.response.send_message("Press the button to receive a mini dhikr reminder:", view=DhikrView())

@bot.tree.command(name="bio", description="Set your profile bio")
async def bio(interaction: discord.Interaction, text: str):
    cursor.execute("INSERT INTO users (id, bio) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET bio = excluded.bio", (interaction.user.id, text))
    db.commit()
    await interaction.response.send_message("✅ Your bio has been updated.", ephemeral=True)

@bot.tree.command(name="afk", description="Set yourself as AFK with an optional reason")
async def afk(interaction: discord.Interaction, reason: str = "AFK"):
    bot.afk_users[interaction.user.id] = {
        "reason": reason,
        "time": time.time(),
        "pings": [],
        "channel_id": interaction.channel_id,
        "guild_id": interaction.guild_id
    }
    await interaction.response.send_message(f"💤 {interaction.user.mention} is now offline/AFK: {reason}")

@bot.tree.command(name="snipe", description="See recently deleted messages")
async def snipe(interaction: discord.Interaction, index: int = 1):
    history = bot.snipe_history.get(interaction.channel.id)
    if not history or index < 1 or index > len(history):
        return await interaction.response.send_message("❌ Nothing to snipe.", ephemeral=True)
    message_id, content, author, created_at, deleted_at, channel_id = history[-index]
    embed = discord.Embed(title="🕵️ Deleted Message", color=discord.Color.red())
    embed.add_field(name="Message ID", value=str(message_id), inline=False)
    embed.add_field(name="Author", value=str(author), inline=False)
    embed.add_field(name="Channel", value=f"<#{channel_id}>", inline=False)
    embed.add_field(name="Sent", value=created_at.strftime("%Y-%m-%d %H:%M:%S UTC"), inline=False)
    embed.add_field(name="Content", value=content or "Embed / attachment")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="snipeid", description="Find a deleted message by message ID")
@app_commands.checks.has_permissions(manage_messages=True)
async def snipeid(interaction: discord.Interaction, message_id: str):
    history = bot.snipe_history.get(interaction.channel.id, [])
    target = None
    for item in reversed(history):
        if str(item[0]) == str(message_id):
            target = item
            break
    if not target:
        return await interaction.response.send_message("❌ That deleted message ID is not in recent history.", ephemeral=True)
    mid, content, author, created_at, deleted_at, channel_id = target
    embed = discord.Embed(title="🕵️ Deleted Message (By ID)", color=discord.Color.red())
    embed.add_field(name="Message ID", value=str(mid), inline=False)
    embed.add_field(name="Author", value=str(author), inline=False)
    embed.add_field(name="Channel", value=f"<#{channel_id}>", inline=False)
    embed.add_field(name="Sent", value=created_at.strftime("%Y-%m-%d %H:%M:%S UTC"), inline=False)
    embed.add_field(name="Deleted", value=deleted_at.strftime("%Y-%m-%d %H:%M:%S UTC"), inline=False)
    embed.add_field(name="Content", value=content or "Embed / attachment", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.command()
@commands.is_owner()
async def sync(ctx):
    await ctx.send("🧹 Cleaning duplicate command scopes and syncing...")
    bot.tree.clear_commands(guild=ctx.guild)
    await bot.tree.sync(guild=ctx.guild)
    synced_global = await bot.tree.sync()
    await ctx.send(
        f"✅ Synced {len(synced_global)} global commands and cleared guild duplicates.\n"
        "If duplicates still show, wait a minute and press Ctrl+R in Discord."
    )

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")
    for guild in bot.guilds:
        await bot.refresh_invite_cache(guild)

@bot.event
async def on_member_join(member: discord.Member):
    channel = bot.get_channel(WELCOME_CHANNEL_ID)
    inviter_text = "Unknown"
    inviter_id = None
    try:
        old_uses = bot.invite_cache.get(member.guild.id, {})
        new_invites = await member.guild.invites()
        new_uses = {inv.code: inv.uses for inv in new_invites}
        for inv in new_invites:
            previous = old_uses.get(inv.code, 0)
            if inv.uses > previous:
                inviter = inv.inviter
                if inviter:
                    inviter_id = inviter.id
                    inviter_text = inviter.mention
                break
        bot.invite_cache[member.guild.id] = new_uses
    except (discord.Forbidden, discord.HTTPException):
        inviter_text = "Unknown (missing invite permissions)"

    cursor.execute(
        "INSERT OR REPLACE INTO invite_joins (invited_user_id, inviter_user_id, joined_at) VALUES (?, ?, ?)",
        (member.id, inviter_id, int(time.time()))
    )
    db.commit()

    if channel:
        await channel.send(
            f"Welcome, {member.mention}! We are happy to have you here.\n"
            f"Invited by: {inviter_text}"
        )

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    now = time.time()
    if before.channel is None and after.channel is not None:
        bot.vc_track[member.id] = (after.channel.id, now)
    elif before.channel is not None and (after.channel is None or before.channel.id != after.channel.id):
        start = bot.vc_track.pop(member.id, None)
        if start:
            channel_id, started_at = start
            seconds = int(now - started_at)
            cursor.execute("INSERT INTO users (id, vc_seconds) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET vc_seconds = vc_seconds + excluded.vc_seconds", (member.id, seconds))
            cursor.execute("INSERT INTO voice_channel_stats (channel_id, user_id, seconds) VALUES (?, ?, ?) ON CONFLICT(channel_id,user_id) DO UPDATE SET seconds = seconds + excluded.seconds", (channel_id, member.id, seconds))
            db.commit()

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.channel.type == discord.ChannelType.private:
        return
    if message.guild is None:
        return
    if message.author.guild_permissions.administrator:
        await bot.process_commands(message)
        return

    if message.author.id in bot.afk_users:
        data = bot.afk_users.pop(message.author.id)
        elapsed = int(time.time() - data["time"])
        ping_lines = []
        for ping in data["pings"][:15]:
            ping_lines.append(
                f"• [{ping['when']}]({ping['jump']}) by **{ping['author']}** in <#{ping['channel_id']}>"
            )
        pings = "\n".join(ping_lines) or "No pings while AFK."
        embed = discord.Embed(title="Welcome Back!", color=discord.Color.green())
        embed.description = (
            f"You were AFK for **{elapsed//60}m {elapsed%60}s**.\n\n"
            f"**Pings received:**\n{pings}"
        )
        await message.reply(embed=embed, mention_author=False)

    for mention in message.mentions:
        if mention.id in bot.afk_users:
            reason = bot.afk_users[mention.id]["reason"]
            bot.afk_users[mention.id]["pings"].append(
                {
                    "when": datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC'),
                    "author": str(message.author),
                    "channel_id": message.channel.id,
                    "jump": message.jump_url,
                }
            )
            await message.channel.send(f"💤 {mention.display_name} is AFK: {reason}", delete_after=5)

    if not is_allowed_link(message):
        await apply_automod_strike(message, "blocked-link")
        return

    blocked_word = contains_blocked_word(message.content)
    if blocked_word:
        await apply_automod_strike(message, f"blocked-word:{blocked_word}")
        return

    content_lower = message.content.lower()
    for trigger, response in AUTORESPONDERS.items():
        if trigger in content_lower and not message.content.startswith("/"):
            await message.channel.send(response)
            break

    cursor.execute("INSERT INTO users (id, msgs, xp) VALUES (?, 1, 5) ON CONFLICT(id) DO UPDATE SET msgs = msgs + 1, xp = xp + 5", (message.author.id,))
    cursor.execute("INSERT INTO channel_messages (channel_id, msgs) VALUES (?, 1) ON CONFLICT(channel_id) DO UPDATE SET msgs = msgs + 1", (message.channel.id,))
    db.commit()

    await bot.process_commands(message)

@bot.event
async def on_message_delete(message: discord.Message):
    if message.author.bot:
        return
    if time.time() - getattr(message.channel, 'last_purge', 0) < 2:
        return
    history = bot.snipe_history[message.channel.id]
    history.append((message.id, message.content or "Embed/Attachment", message.author, message.created_at, datetime.datetime.utcnow(), message.channel.id))

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env file")
bot.run(TOKEN)