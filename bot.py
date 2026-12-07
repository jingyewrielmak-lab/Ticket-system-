
import asyncio
import discord
from discord.ext import commands, tasks
from discord import app_commands
import sqlite3
import datetime
import io
import re
import json
import os
import threading
import random
import uuid
from flask import Flask
from waitress import serve

# =====================================
# CONFIGURATION
# =====================================

TOKEN = os.getenv("DISCORD_TOKEN")
DB = os.getenv("DB_PATH", "tickets.db")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN 没有设置，请在 Render / .env 里设置")

DEFAULT_CATEGORIES = ["General", "Support", "Other"]

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

class TicketBot(commands.Bot):
    async def setup_hook(self):
        # discord.py calls this lifecycle hook once during login.
        init_db()
        await restore_views()
        if not giveaway_end_checker.is_running():
            giveaway_end_checker.start()
        apply_command_localizations()
        synced = await self.tree.sync()
        print(f"Slash commands synced successfully: {len(synced)} commands.")

bot = TicketBot(command_prefix="!", intents=intents)

# =====================================
# FAKE WEBPAGE - 给 Render 看的
# =====================================

app = Flask(__name__)

@app.route("/")
def home():
    return """
    <html>
    <head><title>Ticket Bot</title></head>
    <body style="font-family:sans-serif;text-align:center;padding-top:100px;">
        <h1>✅ Ticket Bot is Online</h1>
        <p>Bot is running normally.</p>
        <p style="color:#888;">This page is just for keeping the service alive.</p>
    </body>
    </html>
    """

@app.route("/health")
def health():
    return "OK", 200

def run_web():
    port = int(os.getenv("PORT", 10000))
    serve(app, host="0.0.0.0", port=port)

# =====================================
# DATABASE
# =====================================

def database():
    con = sqlite3.connect(DB, timeout=5)
    con.execute("PRAGMA busy_timeout=5000")
    return con

def init_db():
    con = database()
    cur = con.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        guild_id INTEGER PRIMARY KEY,
        title TEXT DEFAULT 'Support Ticket',
        description TEXT DEFAULT 'Select a category below.',
        color TEXT DEFAULT '#3498DB',
        categories TEXT DEFAULT '["General","Support","Other"]',
        staff_role INTEGER DEFAULT 0,
        log_channel INTEGER DEFAULT 0,
        parent_category INTEGER DEFAULT 0,
        ticket_limit INTEGER DEFAULT 1,
        language TEXT DEFAULT 'en',
        staff_roles TEXT DEFAULT '[]'
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS tickets (
        channel_id INTEGER PRIMARY KEY,
        guild_id INTEGER,
        owner_id INTEGER,
        category TEXT,
        claimed_by INTEGER DEFAULT 0,
        status TEXT DEFAULT 'open'
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS panels (
        guild_id INTEGER,
        channel_id INTEGER,
        message_id INTEGER
    )
    """)

    # Upgrade old panel records without deleting any existing panel.
    cur.execute("PRAGMA table_info(panels)")
    panel_columns = [row[1] for row in cur.fetchall()]
    for column, declaration in (
        ("title", "TEXT DEFAULT ''"),
        ("description", "TEXT DEFAULT ''"),
        ("color", "TEXT DEFAULT ''"),
        ("categories", "TEXT DEFAULT ''"),
        ("created_at", "TEXT DEFAULT ''"),
    ):
        if column not in panel_columns:
            cur.execute(f"ALTER TABLE panels ADD COLUMN {column} {declaration}")

    # Existing records inherit the server's current panel settings once.
    cur.execute("SELECT rowid, guild_id FROM panels WHERE title='' OR title IS NULL")
    legacy_panels = cur.fetchall()
    for panel_rowid, panel_guild_id in legacy_panels:
        cur.execute("SELECT title, description, color, categories FROM settings WHERE guild_id=?", (panel_guild_id,))
        settings_row = cur.fetchone()
        if settings_row:
            cur.execute(
                "UPDATE panels SET title=?, description=?, color=?, categories=?, created_at=? WHERE rowid=?",
                (*settings_row, datetime.datetime.now(datetime.timezone.utc).isoformat(), panel_rowid)
            )

    cur.execute("""
    CREATE TABLE IF NOT EXISTS blacklist_settings (
        guild_id INTEGER PRIMARY KEY,
        log_channel INTEGER DEFAULT 0,
        staff_roles TEXT DEFAULT '[]'
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS blacklist_cases (
        guild_id INTEGER NOT NULL,
        case_no INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        moderator_id INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        edited_by INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, case_no)
    )
    """)

    cur.execute("PRAGMA table_info(settings)")
    columns = [row[1] for row in cur.fetchall()]
    if "language" not in columns:
        cur.execute("ALTER TABLE settings ADD COLUMN language TEXT DEFAULT 'en'")
    if "staff_roles" not in columns:
        cur.execute("ALTER TABLE settings ADD COLUMN staff_roles TEXT DEFAULT '[]'")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS giveaways (
        giveaway_id TEXT PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        message_id INTEGER,
        host_id INTEGER NOT NULL,
        prize TEXT NOT NULL,
        description TEXT DEFAULT '',
        winner_count INTEGER NOT NULL,
        ends_at INTEGER NOT NULL,
        status TEXT DEFAULT 'active',
        winner_ids TEXT DEFAULT '[]'
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS giveaway_entries (
        giveaway_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        entered_at INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, user_id)
    )
    """)

    con.commit()
    con.close()

def get_settings(guild_id):
    con = database()
    cur = con.cursor()

    cur.execute("SELECT * FROM settings WHERE guild_id=?", (guild_id,))
    row = cur.fetchone()

    if row is None:
        cur.execute("INSERT INTO settings (guild_id) VALUES (?)", (guild_id,))
        con.commit()
        cur.execute("SELECT * FROM settings WHERE guild_id=?", (guild_id,))
        row = cur.fetchone()

    try:
        raw_categories = json.loads(row[4]) if row[4] else DEFAULT_CATEGORIES.copy()
        if not isinstance(raw_categories, list) or not raw_categories:
            raw_categories = DEFAULT_CATEGORIES.copy()

        categories = []
        for item in raw_categories:
            if isinstance(item, dict):
                name = str(item.get("name", "")).strip()
                emoji = str(item.get("emoji", "🎫")).strip() or "🎫"
                description = str(item.get("description", "")).strip()
            else:
                name = str(item).strip()
                emoji = "🎫"
                description = f"Open a ticket for {name}"
            if name:
                categories.append({
                    "name": name[:100],
                    "emoji": emoji[:100],
                    "description": description[:100]
                })

        if not categories or len(categories) > 25:
            categories = [
                {"name": name, "emoji": "🎫", "description": f"Open a ticket for {name}"}
                for name in DEFAULT_CATEGORIES
            ]

    except (json.JSONDecodeError, TypeError, AttributeError):
        categories = [
            {"name": name, "emoji": "🎫", "description": f"Open a ticket for {name}"}
            for name in DEFAULT_CATEGORIES
        ]

    if not row[4]:
        cur.execute(
            "UPDATE settings SET categories=? WHERE guild_id=?",
            (json.dumps(categories), guild_id)
        )
        con.commit()

    result = {
        "title": row[1] or "Support Ticket",
        "description": row[2] or "Select a category below.",
        "color": row[3] or "#3498DB",
        "categories": categories,
        "staff_role": row[5] or 0,
        "staff_roles": (
            [int(x) for x in json.loads(row[10] or "[]")]
            if len(row) > 10 and row[10] else ([int(row[5])] if row[5] else [])
        ),
        "log_channel": row[6] or 0,
        "parent_category": row[7] or 0,
        "ticket_limit": row[8] or 1,
        "language": (row[9] if len(row) > 9 and row[9] else "en")
    }

    con.close()
    return result

LANGUAGES = {
    "en": "English",
    "zh": "中文（简体）",
    "ms": "Bahasa Melayu",
    "de": "Deutsch",
    "hi": "हिन्दी",
    "pt-BR": "Português (Brasil)"
}

TRANSLATIONS = {
    "en": {"language_saved": "✅ Server bot language changed to **{language}**.", "language_title": "Choose Bot Language", "language_desc": "Select a language for this entire server.", "setup_title": "Ticket System Dashboard", "setup_desc": "Your central dashboard for managing the server's ticket system.\n\n⚙️ **Edit Panel**\nUpdate the panel title, description, colour and ticket categories.\n\n🛠️ **Ticket Config**\nChoose staff roles, log channel, ticket category and ticket limits.\n\n📢 **Publish Panel**\nUse `/panel` to publish the ticket panel in a channel.", "config_saved": "✅ Ticket configuration saved.", "admin_only": "Administrator permission required."},
    "zh": {"language_saved": "✅ 此服务器的机器人语言已更改为 **{language}**。", "language_title": "选择机器人语言", "language_desc": "为整个服务器选择机器人显示语言。", "setup_title": "Ticket 系统设置面板", "setup_desc": "在这里集中管理服务器的 Ticket 系统。\n\n⚙️ **编辑面板**\n修改面板标题、介绍、颜色及工单分类。\n\n🛠️ **Ticket 配置**\n选择客服身份组、日志频道、工单分类及数量限制。\n\n📢 **发布面板**\n使用 `/panel` 将工单面板发布到频道。", "config_saved": "✅ Ticket 配置已保存。", "admin_only": "需要服务器管理员权限。"},
    "ms": {"language_saved": "✅ Bahasa bot untuk seluruh pelayan telah ditukar kepada **{language}**.", "language_title": "Pilih Bahasa Bot", "language_desc": "Pilih bahasa untuk seluruh pelayan ini.", "setup_title": "Papan Pemuka Sistem Tiket", "setup_desc": "Urus sistem tiket anda di bawah.\n\n⚙️ **Edit Panel** — Tukar tajuk, penerangan, warna dan kategori.\n\n🛠️ **Konfigurasi Tiket** — Tetapkan peranan staf, saluran log, kategori tiket dan had tiket.\n\n📢 **Terbitkan Panel** — Gunakan /panel.", "config_saved": "✅ Konfigurasi tiket telah disimpan.", "admin_only": "Kebenaran pentadbir diperlukan."},
    "de": {"language_saved": "✅ Die Bot-Sprache dieses Servers wurde auf **{language}** geändert.", "language_title": "Bot-Sprache auswählen", "language_desc": "Wähle eine Sprache für diesen gesamten Server.", "setup_title": "Ticket-System-Dashboard", "setup_desc": "Verwalte unten dein Ticket-System.\n\n⚙️ **Panel bearbeiten** — Titel, Beschreibung, Farbe und Kategorien ändern.\n\n🛠️ **Ticket-Konfiguration** — Support-Rolle, Protokollkanal, Ticket-Kategorie und Limit festlegen.\n\n📢 **Panel veröffentlichen** — Verwende /panel.", "config_saved": "✅ Ticket-Konfiguration gespeichert.", "admin_only": "Administratorberechtigung erforderlich."},
    "hi": {"language_saved": "✅ इस सर्वर की बॉट भाषा **{language}** कर दी गई है।", "language_title": "बॉट की भाषा चुनें", "language_desc": "इस पूरे सर्वर के लिए भाषा चुनें।", "setup_title": "टिकट सिस्टम डैशबोर्ड", "setup_desc": "नीचे टिकट सिस्टम कॉन्फ़िगर करें।\n\n⚙️ **पैनल संपादित करें** — शीर्षक, विवरण, रंग और श्रेणियाँ बदलें।\n\n🛠️ **टिकट कॉन्फ़िगरेशन** — स्टाफ भूमिका, लॉग चैनल, टिकट श्रेणी और सीमा सेट करें।\n\n📢 **पैनल प्रकाशित करें** — /panel का उपयोग करें।", "config_saved": "✅ टिकट कॉन्फ़िगरेशन सहेजा गया।", "admin_only": "एडमिनिस्ट्रेटर अनुमति आवश्यक है।"},
    "pt-BR": {"language_saved": "✅ O idioma do bot deste servidor foi alterado para **{language}**.", "language_title": "Escolher idioma do bot", "language_desc": "Selecione um idioma para todo este servidor.", "setup_title": "Painel do Sistema de Tickets", "setup_desc": "Configure o sistema de tickets abaixo.\n\n⚙️ **Editar painel** — Altere título, descrição, cor e categorias.\n\n🛠️ **Configuração de tickets** — Defina cargo da equipe, canal de logs, categoria e limite.\n\n📢 **Publicar painel** — Use /panel.", "config_saved": "✅ Configuração de tickets salva.", "admin_only": "É necessária permissão de administrador."}
}

def tr(guild_id, key, **kwargs):
    language = get_settings(guild_id).get("language", "en") if guild_id else "en"
    template = TRANSLATIONS.get(language, TRANSLATIONS["en"]).get(key, TRANSLATIONS["en"].get(key, key))
    return template.format(**kwargs)

def set_server_language(guild_id, language):
    if language not in LANGUAGES:
        return
    con = database()
    cur = con.cursor()
    cur.execute("INSERT OR IGNORE INTO settings (guild_id) VALUES (?)", (guild_id,))
    cur.execute("UPDATE settings SET language=? WHERE guild_id=?", (language, guild_id))
    con.commit()
    con.close()

def update_setting(guild_id, column, value):
    allowed = [
        "title", "description", "color",
        "categories", "staff_role",
        "log_channel", "parent_category",
        "ticket_limit", "language", "staff_roles"
    ]

    if column not in allowed:
        return

    con = database()
    cur = con.cursor()
    cur.execute("INSERT OR IGNORE INTO settings (guild_id) VALUES (?)", (guild_id,))
    cur.execute(f"UPDATE settings SET {column}=? WHERE guild_id=?", (value, guild_id))
    con.commit()
    con.close()

def get_ticket(channel_id):
    con = database()
    cur = con.cursor()
    cur.execute("SELECT * FROM tickets WHERE channel_id=?", (channel_id,))
    result = cur.fetchone()
    con.close()
    return result

def staff_check(guild, member):
    if member.guild_permissions.administrator:
        return True
    s = get_settings(guild.id)
    role_ids = set(s.get("staff_roles", []))
    if s.get("staff_role"):
        role_ids.add(s["staff_role"])
    return any(role.id in role_ids for role in member.roles)

async def send_log(guild, title, description):
    s = get_settings(guild.id)
    channel = guild.get_channel(s["log_channel"])
    if channel:
        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.blue(),
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

def get_panel_record(panel_rowid):
    con = database()
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT rowid, guild_id, channel_id, message_id, title, description, color, categories "
            "FROM panels WHERE rowid=?", (panel_rowid,)
        )
        row = cur.fetchone()
        if not row:
            return None
        try:
            categories = json.loads(row[7]) if row[7] else []
        except (TypeError, json.JSONDecodeError):
            categories = []
        return {
            "panel_id": row[0], "guild_id": row[1], "channel_id": row[2],
            "message_id": row[3], "title": row[4] or "Support Ticket",
            "description": row[5] or "Select a category below.",
            "color": row[6] or "#3498DB", "categories": categories
        }
    finally:
        con.close()


def list_panel_records(guild_id):
    con = database()
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT rowid, channel_id, message_id, title FROM panels WHERE guild_id=? ORDER BY rowid DESC",
            (guild_id,)
        )
        return cur.fetchall()
    finally:
        con.close()


def save_panel_record(guild_id, channel_id, message_id, settings):
    con = database()
    try:
        cur = con.cursor()
        cur.execute(
            "INSERT INTO panels (guild_id, channel_id, message_id, title, description, color, categories, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, message_id, settings["title"], settings["description"],
             settings["color"], json.dumps(settings["categories"], ensure_ascii=False),
             datetime.datetime.now(datetime.timezone.utc).isoformat())
        )
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def update_panel_record(panel_rowid, title, description, color, categories):
    con = database()
    try:
        cur = con.cursor()
        cur.execute(
            "UPDATE panels SET title=?, description=?, color=?, categories=? WHERE rowid=?",
            (title, description, color, json.dumps(categories, ensure_ascii=False), panel_rowid)
        )
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


# =====================================
# EMBED
# =====================================

def make_embed(title, description, color):
    try:
        color_value = int(color.replace("#", ""), 16)
    except (ValueError, AttributeError):
        color_value = 0x3498DB
    return discord.Embed(title=title, description=description, color=color_value)

# =====================================
# EDIT PANEL MODAL
# =====================================

class EditPanelModal(discord.ui.Modal):
    def __init__(self, guild_id):
        super().__init__(title="Edit Ticket Panel")
        self.guild_id = guild_id
        s = get_settings(guild_id)

        self.panel_title = discord.ui.TextInput(
            label="Panel Title", default=s["title"], max_length=100
        )
        self.panel_description = discord.ui.TextInput(
            label="Panel Description", default=s["description"],
            style=discord.TextStyle.paragraph, max_length=1000
        )
        self.panel_color = discord.ui.TextInput(
            label="Embed Color (HEX)", default=s["color"], max_length=7
        )
        category_lines = "\n".join(
            f'{item["name"]} | {item["emoji"]} | {item["description"]}'
            for item in s["categories"]
        )
        self.categories = discord.ui.TextInput(
            label="Categories: name | emoji | description",
            default=category_lines[:4000],
            style=discord.TextStyle.paragraph,
            placeholder="入团 | 🎫 | 申请加入团队\n合作 | 🤝 | 商业或社区合作咨询",
            max_length=4000
        )
        self.add_item(self.panel_title)
        self.add_item(self.panel_description)
        self.add_item(self.panel_color)
        self.add_item(self.categories)

    async def on_submit(self, interaction):
        color = self.panel_color.value.strip()
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            await interaction.response.send_message(
                "Invalid HEX color. Example: #3498DB", ephemeral=True
            )
            return

        categories = []
        for line in self.categories.value.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [part.strip() for part in line.split("|", 2)]
            if len(parts) != 3 or not parts[0]:
                await interaction.response.send_message(
                    "Invalid category format. Use: Name | Emoji | Description\nExample: 入团 | 🎫 | 申请加入团队",
                    ephemeral=True
                )
                return
            name, emoji, description = parts
            if not emoji:
                emoji = "🎫"
            if len(name) > 100 or len(emoji) > 100 or len(description) > 100:
                await interaction.response.send_message(
                    "Category name, emoji and description must each be 100 characters or fewer.",
                    ephemeral=True
                )
                return
            categories.append({"name": name, "emoji": emoji, "description": description})

        if not categories or len(categories) > 25:
            await interaction.response.send_message(
                "Please enter between 1 and 25 categories.", ephemeral=True
            )
            return

        update_setting(self.guild_id, "title", self.panel_title.value)
        update_setting(self.guild_id, "description", self.panel_description.value)
        update_setting(self.guild_id, "color", "#" + color.replace("#", ""))
        update_setting(self.guild_id, "categories", json.dumps(categories))

        await interaction.response.send_message(
            "Ticket panel settings saved!", ephemeral=True
        )


class TicketLimitModal(discord.ui.Modal):
    def __init__(self, guild_id):
        super().__init__(title="Open Ticket Limit")
        self.guild_id = guild_id
        current = get_settings(guild_id)["ticket_limit"]
        self.limit = discord.ui.TextInput(
            label="Maximum open tickets per user (1-10)",
            default=str(current), min_length=1, max_length=2
        )
        self.add_item(self.limit)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(self.limit.value.strip())
            if not 1 <= value <= 10:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "Please enter a number from 1 to 10.", ephemeral=True
            )
            return
        update_setting(self.guild_id, "ticket_limit", value)
        await interaction.response.send_message(
            f"✅ Open ticket limit saved: **{value}**.", ephemeral=True
        )


def make_ticket_config_embed(guild_id):
    settings = get_settings(guild_id)
    embed = discord.Embed(
        title="🛠️ Ticket Configuration",
        description="Manage your ticket system settings below. Changes are saved automatically.",
        color=discord.Color.blue()
    )
    embed.add_field(name="👥 Staff Roles", value=f"**{len(settings['staff_roles'])} selected**", inline=True)
    embed.add_field(name="📝 Log Channel", value=f"<#{settings['log_channel']}>" if settings["log_channel"] else "**Not selected**", inline=True)
    embed.add_field(name="📁 Ticket Category", value=f"<#{settings['parent_category']}>" if settings["parent_category"] else "**Not selected**", inline=True)
    embed.add_field(name="🎫 Open Ticket Limit", value=f"**{settings['ticket_limit']}** per user", inline=True)
    embed.add_field(name="Configuration Menu", value="Use the selectors below to choose staff roles, a log channel and the parent category. Use **Set Ticket Limit** to change the limit.", inline=False)
    embed.set_footer(text="Ticket System • Configuration Dashboard")
    return embed


class TicketConfigDashboard(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.add_item(StaffRoleSelect())
        self.add_item(LogChannelSelect())
        self.add_item(TicketCategoryChannelSelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                tr(interaction.guild.id, "admin_only"), ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Set Ticket Limit", style=discord.ButtonStyle.secondary,
                       emoji="🎫", row=3)
    async def set_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketLimitModal(self.guild_id))

    @discord.ui.button(label="Clear Staff Roles", style=discord.ButtonStyle.danger,
                       emoji="🗑️", row=4)
    async def clear_staff_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_setting(self.guild_id, "staff_roles", "[]")
        update_setting(self.guild_id, "staff_role", 0)
        await interaction.response.send_message(
            "✅ All staff roles have been cleared.", ephemeral=True
        )


class StaffRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(
            placeholder="Select staff roles (multiple allowed)",
            min_values=0, max_values=25, row=0
        )

    async def callback(self, interaction: discord.Interaction):
        settings = get_settings(interaction.guild.id)
        role_ids = sorted(set(settings.get("staff_roles", [])) | {role.id for role in self.values})
        update_setting(interaction.guild.id, "staff_roles", json.dumps(role_ids))
        update_setting(interaction.guild.id, "staff_role", role_ids[0] if role_ids else 0)
        await interaction.response.send_message(
            f"✅ Saved. **{len(role_ids)}** staff role(s) are now configured. "
            "You can open the selector again to add another batch. Use **Clear Staff Roles** to reset.",
            ephemeral=True
        )


class LogChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="Select ticket log channel",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1, max_values=1, row=1
        )

    async def callback(self, interaction: discord.Interaction):
        channel = self.values[0]
        update_setting(interaction.guild.id, "log_channel", channel.id)
        await interaction.response.send_message(
            f"✅ Log channel saved: {channel.mention}", ephemeral=True
        )


class TicketCategoryChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="Select ticket parent category",
            channel_types=[discord.ChannelType.category],
            min_values=1, max_values=1, row=2
        )

    async def callback(self, interaction: discord.Interaction):
        category = self.values[0]
        update_setting(interaction.guild.id, "parent_category", category.id)
        await interaction.response.send_message(
            f"✅ Ticket category saved: **{category.name}**", ephemeral=True
        )

class PanelEditModal(discord.ui.Modal):
    def __init__(self, panel_rowid):
        record = get_panel_record(panel_rowid)
        super().__init__(title="Edit Ticket Panel")
        self.panel_rowid = panel_rowid
        self.panel_title = discord.ui.TextInput(label="Panel Title", default=record["title"][:100], max_length=100)
        self.panel_description = discord.ui.TextInput(
            label="Panel Description", default=record["description"][:1000],
            style=discord.TextStyle.paragraph, max_length=1000
        )
        self.panel_color = discord.ui.TextInput(label="Embed Color (HEX)", default=record["color"][:7], max_length=7)
        category_lines = "\n".join(
            f'{item.get("name", "General")} | {item.get("emoji", "🎫")} | {item.get("description", "")}'
            for item in record["categories"] if isinstance(item, dict)
        )
        self.categories = discord.ui.TextInput(
            label="Categories: name | emoji | description", default=(category_lines or "General | 🎫 | Open a ticket")[:4000],
            style=discord.TextStyle.paragraph, max_length=4000
        )
        for item in (self.panel_title, self.panel_description, self.panel_color, self.categories):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        color = self.panel_color.value.strip()
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            await interaction.response.send_message("Invalid HEX color. Example: #3498DB", ephemeral=True)
            return
        categories = []
        for line in self.categories.value.splitlines():
            if not line.strip():
                continue
            parts = [part.strip() for part in line.split("|", 2)]
            if len(parts) != 3 or not parts[0]:
                await interaction.response.send_message("Use: Name | Emoji | Description", ephemeral=True)
                return
            name, emoji, desc = parts
            categories.append({"name": name[:100], "emoji": (emoji or "🎫")[:100], "description": desc[:100]})
        if not categories or len(categories) > 25:
            await interaction.response.send_message("Please enter between 1 and 25 categories.", ephemeral=True)
            return
        record = get_panel_record(self.panel_rowid)
        if not record:
            await interaction.response.send_message("This panel record no longer exists.", ephemeral=True)
            return
        normalized_color = "#" + color.lstrip("#")
        try:
            channel = interaction.guild.get_channel(record["channel_id"]) or await bot.fetch_channel(record["channel_id"])
            message = await channel.fetch_message(record["message_id"])
            embed = make_embed(self.panel_title.value, self.panel_description.value, normalized_color)
            if bot.user:
                embed.set_footer(text=f"{bot.user.name} | Ticket Support", icon_url=bot.user.display_avatar.url)
            view = TicketPanel(record["guild_id"], categories=categories)
            await message.edit(embed=embed, view=view)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                f"Could not update the published panel. Check that the message still exists and the bot can edit it. ({type(exc).__name__})",
                ephemeral=True
            )
            return
        update_panel_record(self.panel_rowid, self.panel_title.value, self.panel_description.value,
                            normalized_color, categories)
        await interaction.response.send_message("✅ Panel updated. The original published message has been edited.", ephemeral=True)


class PanelRecordSelect(discord.ui.Select):
    def __init__(self, guild_id, page=0):
        rows = list_panel_records(guild_id)
        self.page = page
        page_rows = rows[page * 25:(page + 1) * 25]
        options = [discord.SelectOption(
            label=(row[3] or "Untitled Panel")[:100],
            description=f"Channel ID: {row[1]} • Message: {row[2]}"[:100],
            value=str(row[0])
        ) for row in page_rows]
        super().__init__(placeholder="Choose a saved ticket panel", min_values=1, max_values=1,
                         options=options or [discord.SelectOption(label="No saved panels", value="0")])
        self.selected_panel_id = None

    async def callback(self, interaction: discord.Interaction):
        self.selected_panel_id = int(self.values[0])
        record = get_panel_record(self.selected_panel_id)
        if not record:
            await interaction.response.send_message("Panel not found.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Selected **{record['title']}** in <#{record['channel_id']}>. Use Edit or Delete below.",
            ephemeral=True
        )


class PanelManagerView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.page = 0
        self.panel_select = PanelRecordSelect(guild_id, self.page)
        self.add_item(self.panel_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Edit Selected Panel", style=discord.ButtonStyle.primary, emoji="✏️", row=1)
    async def edit_selected(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel_id = self.panel_select.selected_panel_id
        if not panel_id:
            await interaction.response.send_message("Please select a panel first.", ephemeral=True)
            return
        await interaction.response.send_modal(PanelEditModal(panel_id))

    @discord.ui.button(label="Delete Selected Panel", style=discord.ButtonStyle.danger, emoji="🗑️", row=1)
    async def delete_selected(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel_id = self.panel_select.selected_panel_id
        if not panel_id:
            await interaction.response.send_message("Please select a panel first.", ephemeral=True)
            return
        record = get_panel_record(panel_id)
        if not record:
            await interaction.response.send_message("Panel not found.", ephemeral=True)
            return
        try:
            channel = interaction.guild.get_channel(record["channel_id"]) or await bot.fetch_channel(record["channel_id"])
            message = await channel.fetch_message(record["message_id"])
            await message.delete()
        except discord.NotFound:
            pass
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"Could not delete the Discord message ({type(exc).__name__}).", ephemeral=True)
            return
        con = database()
        try:
            con.execute("DELETE FROM panels WHERE rowid=?", (panel_id,))
            con.commit()
        finally:
            con.close()
        await interaction.response.send_message("✅ Selected panel and its saved record have been deleted.", ephemeral=True)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, emoji="◀️", row=2)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page <= 0:
            await interaction.response.send_message("You are already on the first page.", ephemeral=True)
            return
        self.page -= 1
        self.remove_item(self.panel_select)
        self.panel_select = PanelRecordSelect(self.guild_id, self.page)
        self.add_item(self.panel_select)
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, emoji="▶️", row=2)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        total = len(list_panel_records(self.guild_id))
        if (self.page + 1) * 25 >= total:
            await interaction.response.send_message("There are no more saved panels.", ephemeral=True)
            return
        self.page += 1
        self.remove_item(self.panel_select)
        self.panel_select = PanelRecordSelect(self.guild_id, self.page)
        self.add_item(self.panel_select)
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Create A Panel", style=discord.ButtonStyle.success, emoji="➕", row=1)
    async def create_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.channel:
            await interaction.response.send_message("Use this in a server text channel.", ephemeral=True)
            return
        settings = get_settings(self.guild_id)
        embed = make_embed(settings["title"], settings["description"], settings["color"])
        if bot.user:
            embed.set_footer(text=f"{bot.user.name} | Ticket Support", icon_url=bot.user.display_avatar.url)
        message = await interaction.channel.send(embed=embed, view=TicketPanel(self.guild_id, categories=settings["categories"]))
        save_panel_record(self.guild_id, interaction.channel.id, message.id, settings)
        await interaction.response.send_message(f"✅ New panel created in {interaction.channel.mention} and saved.", ephemeral=True)


# =====================================
# SETUP DASHBOARD
# =====================================

class SetupDashboard(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # The dashboard message is public, but every control is administrator-only.
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                tr(interaction.guild.id, "admin_only"), ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Edit Panel", style=discord.ButtonStyle.primary, emoji="⚙️")
    async def edit_panel(self, interaction, button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(tr(interaction.guild.id, "admin_only"), ephemeral=True)
            return
        await interaction.response.send_modal(EditPanelModal(interaction.guild.id))

    @discord.ui.button(label="Ticket Config", style=discord.ButtonStyle.secondary, emoji="🛠️")
    async def ticket_config(self, interaction, button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(tr(interaction.guild.id, "admin_only"), ephemeral=True)
            return
        await interaction.response.send_message(
            embed=make_ticket_config_embed(interaction.guild.id),
            view=TicketConfigDashboard(interaction.guild.id),
            ephemeral=False
        )

    @discord.ui.button(label="Edit & Manage Panels", style=discord.ButtonStyle.secondary, emoji="📋", row=1)
    async def manage_panels(self, interaction, button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(tr(interaction.guild.id, "admin_only"), ephemeral=True)
            return
        rows = list_panel_records(interaction.guild.id)
        if not rows:
            description = (
                "Manage every ticket panel published in this server from one place.\n\n"
                "**No saved panels yet**\n"
                "Create your first panel below. It will be saved automatically so you can edit it later."
            )
        else:
            description = (
                f"Manage your saved ticket panels from this dashboard.\n\n"
                f"**Saved panels:** `{len(rows)}`\n"
                "Choose a panel from the selector, then use the actions below.\n"
                "Changes to an existing panel update its original published message."
            )
            if len(rows) > 25:
                description += f"\n\nPage **1 / {(len(rows) + 24) // 25}** · Use Previous / Next to browse all panels."
        manager_embed = discord.Embed(
            title="🎫  Ticket Panel Manager",
            description=description,
            color=discord.Color.from_rgb(47, 129, 247)
        )
        manager_embed.add_field(
            name="✏️  Edit Panel",
            value="Update the title, description, colour and ticket categories.",
            inline=True
        )
        manager_embed.add_field(
            name="🗑️  Delete Panel",
            value="Remove a selected panel and its saved record.",
            inline=True
        )
        manager_embed.add_field(
            name="➕  Create Panel",
            value="Publish a new panel using the current server settings.",
            inline=False
        )
        manager_embed.set_footer(text="Ticket System • Panel management • Admin actions only")
        await interaction.response.send_message(
            embed=manager_embed, view=PanelManagerView(interaction.guild.id), ephemeral=False
        )

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
    async def refresh(self, interaction, button):
        await interaction.response.edit_message(embed=discord.Embed(
            title=tr(interaction.guild.id, "setup_title"),
            description=tr(interaction.guild.id, "setup_desc"),
            color=discord.Color.blue()), view=self)

# =====================================
# TICKET CONTROLS
# =====================================

class TicketControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Claim", style=discord.ButtonStyle.primary,
        emoji="🙋", custom_id="ticket:claim"
    )
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_ticket(interaction.channel.id)
        if not row:
            await interaction.response.send_message("Ticket not found.", ephemeral=True)
            return
        if not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if row[4] != 0:
            claimed_member = interaction.guild.get_member(row[4])
            claimed_text = claimed_member.mention if claimed_member else f"<@{row[4]}>"
            await interaction.response.send_message(
                f"This ticket has already been claimed by {claimed_text}.", ephemeral=True
            )
            return

        con = database()
        cur = con.cursor()
        cur.execute(
            "UPDATE tickets SET claimed_by=? WHERE channel_id=?",
            (interaction.user.id, interaction.channel.id)
        )
        con.commit()
        con.close()

        await interaction.channel.send(f"{interaction.user.mention} claimed this ticket.")
        confirmation = discord.Embed(
            title="✅ Claim",
            description="You have successfully claimed this ticket.",
            color=discord.Color.green()
        )
        confirmation.set_footer(text="Ticket System")
        await interaction.response.send_message(embed=confirmation, ephemeral=True)
        await send_log(
            interaction.guild, "Ticket Claimed",
            f"{interaction.channel.mention} claimed by {interaction.user.mention}"
        )

    @discord.ui.button(
        label="Close", style=discord.ButtonStyle.danger,
        emoji="🔒", custom_id="ticket:close"
    )
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_ticket(interaction.channel.id)
        if not row:
            await interaction.response.send_message("Ticket not found.", ephemeral=True)
            return

        owner_id = row[2]
        if interaction.user.id != owner_id and not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message("You cannot close this ticket.", ephemeral=True)
            return

        owner = interaction.guild.get_member(owner_id)
        if owner:
            await interaction.channel.set_permissions(owner, send_messages=False)

        con = database()
        cur = con.cursor()
        cur.execute(
            "UPDATE tickets SET status='closed' WHERE channel_id=?",
            (interaction.channel.id,)
        )
        con.commit()
        con.close()

        await interaction.response.edit_message(view=None)

        status_embed = discord.Embed(
            description=f"🔒 **Ticket Closed by {interaction.user.mention}**",
            color=discord.Color.orange(),
            timestamp=discord.utils.utcnow()
        )
        await interaction.channel.send(embed=status_embed)

        controls_embed = discord.Embed(
            description="`Support team ticket controls`",
            color=discord.Color.dark_grey()
        )
        await interaction.channel.send(embed=controls_embed, view=ClosedTicketControls())

        await send_log(
            interaction.guild, "Ticket Closed",
            f"{interaction.channel.mention} closed by {interaction.user.mention}"
        )


class ClosedTicketControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Transcript", style=discord.ButtonStyle.secondary,
        emoji="📄", custom_id="ticket:closed_transcript", row=0
    )
    async def transcript_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_ticket(interaction.channel.id)
        if not row:
            await interaction.response.send_message("Ticket not found.", ephemeral=True)
            return
        if interaction.user.id != row[2] and not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message("You cannot export this ticket.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        lines = []
        async for message in interaction.channel.history(limit=None, oldest_first=True):
            timestamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            body = message.content or ""
            if message.attachments:
                body += " " + " ".join(a.url for a in message.attachments)
            if message.embeds:
                body += f" [Embeds: {len(message.embeds)}]"
            lines.append(f"[{timestamp}] {message.author}: {body}")

        transcript_text = "\n".join(lines) or "No messages found."
        transcript_file = discord.File(
            io.BytesIO(transcript_text.encode("utf-8")),
            filename=f"{interaction.channel.name}-transcript.txt"
        )
        await interaction.followup.send(
            "📄 Transcript exported.", file=transcript_file, ephemeral=True
        )

    @discord.ui.button(
        label="Open", style=discord.ButtonStyle.success,
        emoji="🔓", custom_id="ticket:closed_open", row=0
    )
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_ticket(interaction.channel.id)
        if not row:
            await interaction.response.send_message("Ticket not found.", ephemeral=True)
            return
        if not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return

        owner = interaction.guild.get_member(row[2])
        if owner:
            await interaction.channel.set_permissions(
                owner, view_channel=True, send_messages=True, read_message_history=True
            )

        con = database()
        cur = con.cursor()
        cur.execute(
            "UPDATE tickets SET status='open' WHERE channel_id=?",
            (interaction.channel.id,)
        )
        con.commit()
        con.close()

        await interaction.response.edit_message(
            content=f"🔓 **Ticket Reopened by {interaction.user.mention}**",
            embed=None, view=TicketControls()
        )
        await send_log(
            interaction.guild, "Ticket Reopened",
            f"{interaction.channel.mention} reopened by {interaction.user.mention}"
        )

    @discord.ui.button(
        label="Delete", style=discord.ButtonStyle.danger,
        emoji="🗑️", custom_id="ticket:closed_delete", row=0
    )
    async def delete_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_ticket(interaction.channel.id)
        if not row:
            await interaction.response.send_message("Ticket not found.", ephemeral=True)
            return
        if not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return

        channel = interaction.channel
        await interaction.response.send_message("Deleting ticket in 5 seconds...")
        await send_log(
            interaction.guild, "Ticket Deleted",
            f"{channel.name} deleted by {interaction.user.mention}"
        )
        await discord.utils.sleep_until(
            discord.utils.utcnow() + datetime.timedelta(seconds=5)
        )

        con = database()
        cur = con.cursor()
        cur.execute("DELETE FROM tickets WHERE channel_id=?", (channel.id,))
        con.commit()
        con.close()
        await channel.delete(reason="Ticket deleted by staff")

# =====================================
# TICKET PANEL
# =====================================

class TicketPanel(discord.ui.View):
    def __init__(self, guild_id, categories=None):
        super().__init__(timeout=None)
        if categories is None:
            categories = get_settings(guild_id)["categories"]

        options = [
            discord.SelectOption(
                label=c["name"][:100],
                value=c["name"][:100],
                description=(c["description"] or " ")[:100],
                emoji=(c["emoji"] or None)
            )
            for c in categories
        ]
        self.add_item(TicketCategorySelect(options))

class TicketCategorySelect(discord.ui.Select):
    def __init__(self, options):
        super().__init__(
            placeholder="Select a topic", options=options, custom_id="ticket:category"
        )

    async def callback(self, interaction):
        guild = interaction.guild
        member = interaction.user
        category = self.values[0]

        s = await asyncio.to_thread(get_settings, guild.id)

        def _count_open_tickets():
            con = database()
            try:
                cur = con.cursor()
                cur.execute(
                    "SELECT COUNT(*) FROM tickets WHERE guild_id=? AND owner_id=? AND status='open'",
                    (guild.id, member.id)
                )
                return cur.fetchone()[0]
            finally:
                con.close()

        count = await asyncio.to_thread(_count_open_tickets)

        if count >= s["ticket_limit"]:
            await interaction.response.send_message(
                "You have reached your open ticket limit.", ephemeral=True
            )
            return

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True,
                read_message_history=True, manage_channels=True
            )
        }

        staff_role_ids = set(s.get("staff_roles", []))
        if s.get("staff_role"):
            staff_role_ids.add(s["staff_role"])
        for role_id in staff_role_ids:
            staff_role = guild.get_role(role_id)
            if staff_role:
                overwrites[staff_role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                )

        parent = guild.get_channel(s["parent_category"])
        if not isinstance(parent, discord.CategoryChannel):
            parent = None

        channel_name = "ticket-" + re.sub(r"[^a-z0-9-]", "-", member.name.lower())[:80]

        channel = await guild.create_text_channel(
            name=channel_name, overwrites=overwrites, category=parent,
            topic=f"Ticket owner: {member.id} | Category: {category}"
        )

        def _insert_ticket():
            con = database()
            try:
                cur = con.cursor()
                cur.execute(
                    "INSERT INTO tickets (channel_id, guild_id, owner_id, category) VALUES (?, ?, ?, ?)",
                    (channel.id, guild.id, member.id, category)
                )
                con.commit()
            finally:
                con.close()

        await asyncio.to_thread(_insert_ticket)

        embed = discord.Embed(
            title="Ticket Created",
            description=(
                f"Welcome {member.mention}!\n\n"
                f"**Category:** {category}\n"
                "Please describe your issue and our staff team will assist you shortly."
            ),
            color=discord.Color.blue(),
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        if bot.user:
            embed.set_footer(
                text=f"{bot.user.name} | Ticket Support",
                icon_url=bot.user.display_avatar.url
            )

        await channel.send(content=member.mention, embed=embed, view=TicketControls())

        await interaction.response.send_message(
            f"Your ticket has been created: {channel.mention}", ephemeral=True
        )

        await send_log(
            guild, "Ticket Created",
            f"{channel.mention}\nOwner: {member.mention}\nCategory: {category}"
        )

# =====================================
# SLASH COMMANDS
# =====================================

@bot.tree.command(name="setup", description="Open the Ticket System dashboard")
@app_commands.checks.has_permissions(administrator=True)
async def setup(interaction):
    embed = discord.Embed(
        title=tr(interaction.guild.id, "setup_title"),
        description=tr(interaction.guild.id, "setup_desc"),
        color=discord.Color.blue()
    )
    embed.add_field(
        name="🔐 Access",
        value="This dashboard is visible to everyone. Only server administrators can use its controls.",
        inline=False
    )
    embed.set_footer(text="Ticket System • Server dashboard • Administrator controls")
    await interaction.response.send_message(
        embed=embed, view=SetupDashboard(), ephemeral=False
    )

@bot.tree.command(name="panel", description="Publish the ticket panel")
@app_commands.checks.has_permissions(administrator=True)
async def panel(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        if interaction.guild is None or interaction.channel is None:
            await interaction.followup.send(
                "❌ This command must be used inside a server text channel.", ephemeral=True
            )
            return

        s = await asyncio.wait_for(
            asyncio.to_thread(get_settings, interaction.guild.id), timeout=10
        )

        embed = make_embed(s["title"], s["description"], s["color"])
        if bot.user:
            embed.set_footer(
                text=f"{bot.user.name} | Ticket Support",
                icon_url=bot.user.display_avatar.url
            )

        view = TicketPanel(interaction.guild.id, categories=s["categories"])
        message = await asyncio.wait_for(
            interaction.channel.send(embed=embed, view=view), timeout=20
        )

        await asyncio.wait_for(
            asyncio.to_thread(save_panel_record, interaction.guild.id, interaction.channel.id, message.id, s),
            timeout=10
        )

        await interaction.followup.send(
            f"✅ Ticket panel published in {interaction.channel.mention}.", ephemeral=True
        )

    except asyncio.TimeoutError:
        await interaction.followup.send(
            "⏱️ Publishing the panel took too long. Please check the Render logs and try again.",
            ephemeral=True
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "❌ I do not have permission to send messages or embeds in this channel. "
            "Please check View Channel, Send Messages, and Embed Links permissions.",
            ephemeral=True
        )
    except discord.HTTPException as exc:
        response_text = getattr(exc, "text", "") or str(exc)
        print(f"[PANEL HTTP ERROR] status={exc.status} code={getattr(exc, 'code', 'unknown')} response={response_text}")
        safe_detail = response_text[:1200]
        await interaction.followup.send(
            f"❌ Discord could not publish the panel (HTTP {exc.status}).\n"
            f"Details: ```{safe_detail}```",
            ephemeral=True
        )
    except Exception as exc:
        print(f"[PANEL ERROR] {type(exc).__name__}: {exc}")
        await interaction.followup.send(
            "❌ An error occurred while publishing the panel. The error has been recorded in the Render logs.",
            ephemeral=True
        )


BOT_INVITE_URL = (
    "https://discord.com/oauth2/authorize?client_id=1576566185313706046"
    "&scope=bot%20applications.commands"
)


FAQ_ITEMS = [
    {"label":"How do I create a panel?","description":"Create and configure your ticket panel.","emoji":"🧩","steps":[
        ("Open the dashboard","Run `/setup` in your server. You must have Administrator permission."),
        ("Edit the panel","Click **Edit Panel** to set the panel title, description, embed colour and ticket categories."),
        ("Configure ticket settings","Open **Ticket Config**. Select your staff roles, log channel and ticket parent category, then set the open-ticket limit."),
        ("Publish the panel","Run `/panel` in the text channel where members should open tickets.")]},
    {"label":"How do I send a panel?","description":"Publish the panel in a channel.","emoji":"📨","steps":[
        ("Choose the channel","Open the text channel where members should create tickets."),
        ("Publish the panel","Run `/panel`. You need Administrator permission."),
        ("Check the message","The bot posts your configured embed and category selector in that channel."),
        ("Ready","Members can select a category to create a private ticket channel.")]},
    {"label":"How can I grant my team access to tickets?","description":"Select one or more staff roles.","emoji":"👥","steps":[
        ("Open Ticket Config","Run `/setup` and click **Ticket Config**."),
        ("Select staff roles","Open **Select staff roles (multiple allowed)** and choose the roles that should access tickets."),
        ("Add more roles","Open the selector again to add another batch. New selections are added to the saved list."),
        ("Finish","Use **Clear Staff Roles** to remove all configured staff roles. Administrators can still manage tickets.")]},
    {"label":"How do I add or remove users from a ticket?","description":"Manage a member's access to a ticket.","emoji":"➕","steps":[
        ("Open the ticket","Go to the ticket channel where you want to change access."),
        ("Add a member","Run `/ticket-add` and select the member who needs access."),
        ("Remove a member","Run `/ticket-remove` and select the member whose access should be removed."),
        ("Permissions","Only configured staff members or administrators can manage ticket members.")]},
    {"label":"How do I set a ticket log channel?","description":"Choose where ticket event logs are sent.","emoji":"📝","steps":[
        ("Open the dashboard","Run `/setup` and click **Ticket Config**."),
        ("Choose the log channel","Use **Select ticket log channel** and choose a text channel."),
        ("Save automatically","The selection is saved automatically. You do not need to enter a channel ID."),
        ("Check it","Ticket events will be sent to the selected log channel.")]},
    {"label":"Where are new tickets created?","description":"Choose the parent category for ticket channels.","emoji":"📁","steps":[
        ("Open Ticket Config","Run `/setup` and click **Ticket Config**."),
        ("Select a category","Use **Select ticket parent category** and choose the Discord category where ticket channels should be created."),
        ("Save automatically","The selected category is saved automatically."),
        ("Create a ticket","When a member selects a category from your published panel, the new private ticket channel is created there.")]},
    {"label":"How does claiming work?","description":"Assign an open ticket to a staff member.","emoji":"🙋","steps":[
        ("Open the ticket","Go to an open ticket channel."),
        ("Claim the ticket","A staff member can click **Claim** on the ticket message or use `/claim`."),
        ("Check the result","The bot records who claimed the ticket and posts a confirmation."),
        ("Release a claim","Use `/unclaim` if the ticket needs to be made available again.")]},
    {"label":"How do I reopen a closed ticket?","description":"Restore access to a closed ticket.","emoji":"🔓","steps":[
        ("Find the closed ticket","Open the ticket channel that has been closed."),
        ("Reopen it","A staff member can click **Open** in the closed-ticket controls or use `/open`."),
        ("Restore access","The bot changes the ticket status back to open and restores the owner's access."),
        ("Ready","The ticket can be used again.")]},
    {"label":"How do I limit open tickets per user?","description":"Set the maximum number of open tickets.","emoji":"🎫","steps":[
        ("Open Ticket Config","Run `/setup` and click **Ticket Config**."),
        ("Set the limit","Click **Set Ticket Limit** and enter a number from 1 to 10."),
        ("Save","Submit the setting. The bot saves the new limit automatically."),
        ("How it works","When a member reaches the limit, they cannot create another ticket until an open ticket is closed.")]},
    {"label":"How do I export a transcript?","description":"Export the messages in a ticket.","emoji":"📄","steps":[
        ("Open the ticket","Go to the ticket channel whose messages you want to export."),
        ("Run the command","Use `/transcript` in that ticket channel."),
        ("Receive the file","The bot generates a transcript file containing the ticket messages."),
        ("Closed tickets","The **Transcript** button in the closed-ticket controls can also export the transcript.")]},
    {"label":"Which permissions does the bot need?","description":"Review the permissions needed for ticket features.","emoji":"🔐","steps":[
        ("Basic channel access","**View Channels**, **Send Messages** and **Read Message History** let the bot access ticket and log channels."),
        ("Embeds and files","**Embed Links** and **Attach Files** allow the bot to send formatted panels and transcript files."),
        ("Ticket channel management","**Manage Channels** is needed to create ticket channels and manage their permission overwrites."),
        ("Role position","Place the bot's role high enough in the server role list to manage the relevant channel permissions.")]}
]


def make_help_embed(section="home"):
    if section == "home":
        embed = discord.Embed(
            title="Ticket System Help Menu",
            description=(
                "Ticket System is your all-in-one ticketing bot. Explore its features "
                "and configure the best support system for your server!"
            ),
            color=discord.Color.blue()
        )
        embed.add_field(
            name="⌨️ Commands",
            value="Browse the available commands and discover useful tools for managing tickets.",
            inline=False
        )
        embed.add_field(
            name="💬 FAQ",
            value="Find step-by-step answers to common questions about using the ticket system.",
            inline=False
        )
        embed.add_field(
            name="⚙️ Setup",
            value="Follow the setup guide to configure the bot for the first time on your server.",
            inline=False
        )
        embed.set_footer(text="Ticket System Help Center")
        return embed

    pages = {
        "commands": ("Ticket System Commands",
                     "**General**\n`/help` — Open this public help menu\n`/invite` — Get the bot invite link\n"
                     "`/language` — Change the server bot language\n\n"
                     "**Ticket Management**\n`/open` — Reopen the current ticket\n`/claim` — Claim the current ticket\n"
                     "`/unclaim` — Remove the current ticket claim\n`/transfer` — Transfer a claimed ticket\n"
                     "`/close` — Close the current ticket\n`/ticket-add` — Add a member\n"
                     "`/ticket-remove` — Remove a member\n`/transcript` — Export a transcript\n\n"
                     "**Administration**\n`/setup` — Open setup dashboard\n"
                     "`/ticket-config` — Open ticket configuration\n`/panel` — Publish ticket panel\n"
                     "`/say` — Send a message (bot owner only)\n"
                     "`/developer-where` — View bot servers (bot owner only)\n"
                     "`/giveaway-create` — Create a giveaway\n`/giveaway-end` — End a giveaway\n\n"
                     "**Moderation**\n`/blacklist` — Ban a member from this server (posts in the channel where used)\n"
                     "`/unblacklist` — Unban a member from this server\n"
                     "`/blacklist-edit` — Edit a blacklist case reason"),
        "setup": ("Ticket System Setup Guide",
                  "**1. Open the dashboard**\nRun `/setup` as a server administrator.\n\n"
                  "**2. Configure tickets**\nOpen **Ticket Config**, select staff roles, a log channel "
                  "and a ticket parent category. Set the ticket limit.\n\n"
                  "**3. Edit your panel**\nUse **Edit Panel** to set the title, description, colour and categories.\n\n"
                  "**4. Publish the panel**\nRun `/panel` in the channel where members should open tickets.\n\n"
                  "The bot needs View Channels, Send Messages, Read Message History, Embed Links, "
                  "Attach Files and Manage Channels permissions. For blacklist commands, also grant **Ban Members**.")
    }
    title, description = pages.get(section, pages["home"])
    return discord.Embed(title=title, description=description, color=discord.Color.blue())


def make_faq_directory_embed():
    embed = discord.Embed(title="Ticket System FAQ",
                          description="Select a question below to view its step-by-step instructions.",
                          color=discord.Color.blue())
    embed.set_footer(text="Ticket System • Help Center")
    return embed


def make_faq_answer_embed(index):
    item = FAQ_ITEMS[index]
    embed = discord.Embed(title=item["label"],
                          description="Follow these steps to complete the task:",
                          color=discord.Color.blue())
    for number, (heading, body) in enumerate(item["steps"], start=1):
        embed.add_field(name=f"Step {number} — {heading}", value=body, inline=False)
    embed.set_footer(text=f"Ticket System FAQ • Question {index + 1} of {len(FAQ_ITEMS)}")
    return embed


class FAQQuestionSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label="Return", value="return", emoji="⬅️")]
        options.extend(
            discord.SelectOption(label=item["label"][:100], value=str(index),
                                 description=item["description"][:100], emoji=item["emoji"])
            for index, item in enumerate(FAQ_ITEMS)
        )
        super().__init__(placeholder="Select your question", min_values=1, max_values=1,
                         options=options, custom_id="help:faq_question")

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "return":
            await interaction.response.edit_message(embed=make_help_embed("home"),
                                                     view=HelpMenuView())
            return
        await interaction.response.edit_message(embed=make_faq_answer_embed(int(self.values[0])),
                                                 view=FAQAnswerView())


class FAQDirectoryView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(FAQQuestionSelect())


class FAQAnswerView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="More FAQ", style=discord.ButtonStyle.secondary, emoji="💬", custom_id="help:faq_more")
    async def more_faq(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=make_faq_directory_embed(),
                                                 view=FAQDirectoryView())


class HelpMenuSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Select what you need help with", min_values=1, max_values=1,
                         options=[
                             discord.SelectOption(label="Home", value="home", emoji="🎫"),
                             discord.SelectOption(label="Commands", value="commands", emoji="⌨️"),
                             discord.SelectOption(label="FAQ", value="faq", emoji="💬"),
                             discord.SelectOption(label="Setup", value="setup", emoji="⚙️")
                         ], custom_id="help:menu")

    async def callback(self, interaction: discord.Interaction):
        # Acknowledge the component interaction first, then edit the public help message.
        # This avoids Discord's "application did not respond" timeout on slow callbacks.
        section = self.values[0]
        try:
            if section == "faq":
                embed = make_faq_directory_embed()
                view = FAQDirectoryView()
            else:
                if section not in ("home", "commands", "setup"):
                    section = "home"
                embed = make_help_embed(section)
                view = HelpMenuView()

            await interaction.response.defer()
            await interaction.edit_original_response(embed=embed, view=view)
        except Exception as exc:
            print(f"Help menu callback failed ({section}): {type(exc).__name__}: {exc}")
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "The help menu could not be opened. Please try again or contact an administrator.",
                        ephemeral=True
                    )
                else:
                    await interaction.response.send_message(
                        "The help menu could not be opened. Please try again or contact an administrator.",
                        ephemeral=True
                    )
            except Exception as followup_exc:
                print(f"Help menu error response failed: {type(followup_exc).__name__}: {followup_exc}")


class HelpMenuView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(HelpMenuSelect())


@bot.tree.command(name="help", description="Open the public Ticket System help menu")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=make_help_embed("home"),
                                             view=HelpMenuView(), ephemeral=False)


# =====================================
# SERVER BLACKLIST / DISCORD BAN
# =====================================

def get_blacklist_case_by_user(guild_id: int, user_id: int):
    con = database()
    cur = con.cursor()
    cur.execute(
        """SELECT case_no, user_id, reason, moderator_id, active, created_at, edited_by
           FROM blacklist_cases WHERE guild_id=? AND user_id=? AND active=1
           ORDER BY case_no DESC LIMIT 1""",
        (guild_id, user_id)
    )
    row = cur.fetchone()
    con.close()
    return row


def get_next_blacklist_case(guild_id: int):
    con = database()
    cur = con.cursor()
    cur.execute(
        "SELECT COALESCE(MAX(case_no), 0) + 1 FROM blacklist_cases WHERE guild_id=?",
        (guild_id,)
    )
    number = cur.fetchone()[0]
    con.close()
    return number


def save_blacklist_case(guild_id: int, case_no: int, user_id: int,
                        reason: str, moderator_id: int):
    con = database()
    cur = con.cursor()
    cur.execute(
        """INSERT INTO blacklist_cases
           (guild_id, case_no, user_id, reason, moderator_id, active, created_at, edited_by)
           VALUES (?, ?, ?, ?, ?, 1, ?, 0)""",
        (guild_id, case_no, user_id, reason, moderator_id,
         datetime.datetime.now(datetime.timezone.utc).isoformat())
    )
    con.commit()
    con.close()


def edit_blacklist_case(guild_id: int, user_id: int, reason: str, editor_id: int):
    con = database()
    cur = con.cursor()
    cur.execute(
        """UPDATE blacklist_cases SET reason=?, edited_by=?
           WHERE guild_id=? AND user_id=? AND active=1""",
        (reason, editor_id, guild_id, user_id)
    )
    changed = cur.rowcount > 0
    con.commit()
    con.close()
    return changed


def deactivate_blacklist_case(guild_id: int, user_id: int):
    con = database()
    cur = con.cursor()
    cur.execute(
        """UPDATE blacklist_cases SET active=0
           WHERE guild_id=? AND user_id=? AND active=1""",
        (guild_id, user_id)
    )
    changed = cur.rowcount > 0
    con.commit()
    con.close()
    return changed


def make_blacklist_embed(title, case_no, member, reason, moderator, color):
    embed = discord.Embed(title=title, color=color)
    embed.add_field(name="Blacklisted by", value=moderator.mention, inline=False)
    embed.add_field(name="Offender", value=f"{member.mention}\n`{member.id}`", inline=False)
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    embed.set_footer(text=f"Case #{case_no}")
    embed.timestamp = datetime.datetime.now(datetime.timezone.utc)
    return embed


async def send_blacklist_log(interaction: discord.Interaction, embed):
    channel = interaction.channel
    if channel is None:
        return False
    try:
        await channel.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def check_blacklist_staff(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.", ephemeral=True
        )
        return False
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "You need Administrator permission to use this command.", ephemeral=True
        )
        return False
    if not interaction.guild.me.guild_permissions.ban_members:
        await interaction.response.send_message(
            "The bot is missing the **Ban Members** permission.", ephemeral=True
        )
        return False
    return True


@bot.tree.command(name="blacklist", description="Ban a member from this server and record a case")
@app_commands.describe(member="Member to ban from this server", reason="Reason for the ban")
async def blacklist_command(interaction: discord.Interaction, member: discord.Member, reason: str):
    if not await check_blacklist_staff(interaction):
        return
    reason = reason.strip()
    if not reason:
        await interaction.response.send_message("Please provide a reason.", ephemeral=True)
        return
    if member.id == interaction.user.id:
        await interaction.response.send_message("You cannot blacklist yourself.", ephemeral=True)
        return
    if member.id == interaction.guild.owner_id:
        await interaction.response.send_message("The server owner cannot be banned by the bot.", ephemeral=True)
        return
    # Global Bot Owner protection: this bot's /blacklist cannot ban its application owner.
    try:
        if await bot.is_owner(member):
            await interaction.response.send_message(
                "🛡️ This user is the Ticket System Bot Owner and is protected from /blacklist.",
                ephemeral=True
            )
            return
    except discord.HTTPException:
        await interaction.response.send_message(
            "I could not verify Bot Owner protection right now. No ban was performed; please try again.",
            ephemeral=True
        )
        return
    if member.id == bot.user.id:
        await interaction.response.send_message("The bot cannot blacklist itself.", ephemeral=True)
        return
    if member.top_role >= interaction.user.top_role and interaction.user.id != interaction.guild.owner_id:
        await interaction.response.send_message(
            "You cannot blacklist a member whose highest role is equal to or higher than yours.",
            ephemeral=True
        )
        return
    if member.top_role >= interaction.guild.me.top_role:
        await interaction.response.send_message(
            "Move the bot's role above this member's highest role, then try again.",
            ephemeral=True
        )
        return
    existing = get_blacklist_case_by_user(interaction.guild.id, member.id)
    if existing:
        await interaction.response.send_message(
            f"This member already has an active blacklist case (Case #{existing[0]}).",
            ephemeral=True
        )
        return

    await interaction.response.defer()
    case_no = get_next_blacklist_case(interaction.guild.id)
    try:
        await interaction.guild.ban(
            member, reason=f"Case #{case_no} | {reason[:400]} | Moderator: {interaction.user} ({interaction.user.id})",
            delete_message_seconds=0
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "Discord refused the ban. Check the bot's **Ban Members** permission and role position.",
            ephemeral=True
        )
        return
    except discord.HTTPException as exc:
        await interaction.followup.send(f"Ban failed: {exc}", ephemeral=True)
        return

    save_blacklist_case(interaction.guild.id, case_no, member.id, reason, interaction.user.id)
    embed = make_blacklist_embed(
        "User Blacklisted", case_no, member, reason,
        interaction.user, discord.Color.red()
    )
    logged = await send_blacklist_log(interaction, embed)
    status = "Blacklist record posted in this channel." if logged else "Ban succeeded, but I could not post the record here. Check the bot's View Channel, Send Messages and Embed Links permissions."
    await interaction.followup.send(status, ephemeral=True)


@bot.tree.command(name="unblacklist", description="Unban a user from this server")
@app_commands.describe(user_id="Discord user ID to unban", reason="Reason for unbanning")
async def unblacklist_command(interaction: discord.Interaction, user_id: str, reason: str):
    if not await check_blacklist_staff(interaction):
        return
    reason = reason.strip()
    if not reason:
        await interaction.response.send_message("Please provide a reason.", ephemeral=True)
        return
    try:
        target_id = int(user_id.strip())
    except ValueError:
        await interaction.response.send_message("Enter a valid Discord user ID.", ephemeral=True)
        return

    case = get_blacklist_case_by_user(interaction.guild.id, target_id)
    if not case:
        await interaction.response.send_message(
            "No active blacklist case was found for that user in this server.", ephemeral=True
        )
        return

    await interaction.response.defer()
    try:
        await interaction.guild.unban(
            discord.Object(id=target_id),
            reason=f"Unblacklist Case #{case[0]} | {reason[:400]} | Moderator: {interaction.user} ({interaction.user.id})"
        )
    except discord.NotFound:
        await interaction.followup.send(
            "This user is not currently banned in this server. The case remains unchanged.",
            ephemeral=True
        )
        return
    except discord.Forbidden:
        await interaction.followup.send("The bot is missing permission to unban members.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        await interaction.followup.send(f"Unban failed: {exc}", ephemeral=True)
        return

    deactivate_blacklist_case(interaction.guild.id, target_id)
    embed = discord.Embed(title="User Unblacklisted", color=discord.Color.green())
    embed.add_field(name="Unblacklisted by", value=interaction.user.mention, inline=False)
    embed.add_field(name="Offender", value=f"<@{target_id}>\n`{target_id}`", inline=False)
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    embed.set_footer(text=f"Case #{case[0]}")
    embed.timestamp = datetime.datetime.now(datetime.timezone.utc)
    logged = await send_blacklist_log(interaction, embed)
    status = "Unblacklist record posted in this channel." if logged else "Unban succeeded, but I could not post the record here. Check the bot's View Channel, Send Messages and Embed Links permissions."
    await interaction.followup.send(status, ephemeral=True)


@bot.tree.command(name="blacklist-edit", description="Edit the reason for an active blacklist case")
@app_commands.describe(user_id="Discord user ID of the banned user", reason="Updated reason")
async def blacklist_edit_command(interaction: discord.Interaction, user_id: str, reason: str):
    if not await check_blacklist_staff(interaction):
        return
    reason = reason.strip()
    if not reason:
        await interaction.response.send_message("Please provide a reason.", ephemeral=True)
        return
    try:
        target_id = int(user_id.strip())
    except ValueError:
        await interaction.response.send_message("Enter a valid Discord user ID.", ephemeral=True)
        return
    case = get_blacklist_case_by_user(interaction.guild.id, target_id)
    if not case:
        await interaction.response.send_message(
            "No active blacklist case was found for that user in this server.", ephemeral=True
        )
        return
    if not edit_blacklist_case(interaction.guild.id, target_id, reason, interaction.user.id):
        await interaction.response.send_message("Could not update the case.", ephemeral=True)
        return

    embed = discord.Embed(title="User Blacklisted", color=discord.Color.red())
    embed.add_field(name="Blacklisted by", value=f"<@{case[3]}>", inline=False)
    embed.add_field(name="Offender", value=f"<@{target_id}>\n`{target_id}`", inline=False)
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    embed.add_field(name="Edited by", value=interaction.user.mention, inline=False)
    embed.set_footer(text=f"Case #{case[0]}")
    embed.timestamp = datetime.datetime.now(datetime.timezone.utc)
    logged = await send_blacklist_log(interaction, embed)
    status = "Updated blacklist record posted in this channel." if logged else "The case was updated, but I could not post the record here. Check the bot's View Channel, Send Messages and Embed Links permissions."
    await interaction.response.send_message(status, ephemeral=True)


@bot.tree.command(name="invite", description="Get the Ticket System bot invite link")
async def invite_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Ticket System Invite & Support",
        description=f"[Ticket System – Bot Invite]({BOT_INVITE_URL})",
        color=discord.Color.blue()
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def ticket_command_row(interaction):
    if interaction.guild is None or interaction.channel is None:
        await interaction.response.send_message(
            "This command can only be used inside a server ticket channel.",
            ephemeral=True
        )
        return None
    row = get_ticket(interaction.channel.id)
    if not row:
        await interaction.response.send_message(
            "This channel is not a registered ticket.", ephemeral=True
        )
        return None
    return row


@bot.tree.command(name="claim", description="Claim the current ticket")
async def claim_command(interaction: discord.Interaction):
    row = await ticket_command_row(interaction)
    if row is None:
        return
    if not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return
    if row[4]:
        await interaction.response.send_message(
            f"This ticket has already been claimed by <@{row[4]}>.", ephemeral=True
        )
        return
    con = database()
    con.execute("UPDATE tickets SET claimed_by=? WHERE channel_id=?",
                (interaction.user.id, interaction.channel.id))
    con.commit()
    con.close()
    await interaction.channel.send(f"{interaction.user.mention} claimed this ticket.")
    confirmation = discord.Embed(
        title="✅ Claim",
        description="You have successfully claimed this ticket.",
        color=discord.Color.green()
    )
    confirmation.set_footer(text="Ticket System")
    await interaction.response.send_message(embed=confirmation, ephemeral=True)
    await send_log(interaction.guild, "Ticket Claimed",
                   f"{interaction.channel.mention} claimed by {interaction.user.mention}")


@bot.tree.command(name="transfer", description="Transfer a claimed ticket to another staff member")
@app_commands.describe(member="The staff member who should receive this ticket")
async def transfer_command(interaction: discord.Interaction, member: discord.Member):
    row = await ticket_command_row(interaction)
    if row is None:
        return

    if not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return

    if row[5] != "open":
        await interaction.response.send_message(
            "You can only transfer an open ticket.", ephemeral=True
        )
        return

    if not row[4]:
        await interaction.response.send_message(
            "This ticket has not been claimed yet. Use `/claim` first.",
            ephemeral=True
        )
        return

    if member.bot or not staff_check(interaction.guild, member):
        await interaction.response.send_message(
            "Please select a valid staff member with a configured staff role.",
            ephemeral=True
        )
        return

    if member.id == row[4]:
        await interaction.response.send_message(
            "This ticket is already claimed by that staff member.",
            ephemeral=True
        )
        return

    con = database()
    con.execute(
        "UPDATE tickets SET claimed_by=? WHERE channel_id=?",
        (member.id, interaction.channel.id)
    )
    con.commit()
    con.close()

    await interaction.response.send_message(
        f"🔁 Ticket transferred from <@{row[4]}> to {member.mention}."
    )
    await send_log(
        interaction.guild,
        "Ticket Transferred",
        f"{interaction.channel.mention} transferred from <@{row[4]}> "
        f"to {member.mention} by {interaction.user.mention}"
    )


@bot.tree.command(name="unclaim", description="Remove the claim from the current ticket")
async def unclaim_command(interaction: discord.Interaction):
    row = await ticket_command_row(interaction)
    if row is None:
        return

    if not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return

    if not row[4]:
        await interaction.response.send_message(
            "This ticket is not currently claimed.", ephemeral=True
        )
        return

    if row[4] != interaction.user.id and not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Only the staff member who claimed this ticket or an administrator can unclaim it.",
            ephemeral=True
        )
        return

    previous_claimer = row[4]
    con = database()
    con.execute(
        "UPDATE tickets SET claimed_by=0 WHERE channel_id=?",
        (interaction.channel.id,)
    )
    con.commit()
    con.close()

    await interaction.response.send_message(
        f"↩️ Ticket claim removed by {interaction.user.mention}. "
        f"It is no longer assigned to <@{previous_claimer}>."
    )
    await send_log(
        interaction.guild,
        "Ticket Unclaimed",
        f"{interaction.channel.mention} was unclaimed by {interaction.user.mention}. "
        f"Previous claimant: <@{previous_claimer}>"
    )


@bot.tree.command(name="close", description="Close the current ticket")
async def close_command(interaction: discord.Interaction):
    row = await ticket_command_row(interaction)
    if row is None:
        return
    if interaction.user.id != row[2] and not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message("You cannot close this ticket.", ephemeral=True)
        return
    owner = interaction.guild.get_member(row[2])
    if owner:
        await interaction.channel.set_permissions(owner, send_messages=False)
    con = database()
    con.execute("UPDATE tickets SET status='closed' WHERE channel_id=?",
                (interaction.channel.id,))
    con.commit()
    con.close()
    await interaction.response.send_message("Ticket closed.", ephemeral=True)
    status_embed = discord.Embed(
        description=f"**Ticket closed by {interaction.user.mention}**",
        color=discord.Color.orange(),
        timestamp=discord.utils.utcnow()
    )
    await interaction.channel.send(embed=status_embed)
    controls_embed = discord.Embed(
        description="`Support team ticket controls`",
        color=discord.Color.dark_grey()
    )
    await interaction.channel.send(embed=controls_embed, view=ClosedTicketControls())
    await send_log(interaction.guild, "Ticket Closed",
                   f"{interaction.channel.mention} closed by {interaction.user.mention}")


@bot.tree.command(name="open", description="Reopen the current closed ticket")
async def open_command(interaction: discord.Interaction):
    row = await ticket_command_row(interaction)
    if row is None:
        return
    if not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return
    if row[5] == "open":
        await interaction.response.send_message("This ticket is already open.", ephemeral=True)
        return
    owner = interaction.guild.get_member(row[2])
    if owner:
        await interaction.channel.set_permissions(
            owner, view_channel=True, send_messages=True, read_message_history=True
        )
    con = database()
    con.execute("UPDATE tickets SET status='open' WHERE channel_id=?",
                (interaction.channel.id,))
    con.commit()
    con.close()
    await interaction.response.send_message(
        f"🔓 Ticket reopened by {interaction.user.mention}.", view=TicketControls()
    )
    await send_log(interaction.guild, "Ticket Reopened",
                   f"{interaction.channel.mention} reopened by {interaction.user.mention}")


@bot.tree.command(name="ticket-config", description="Open the ticket configuration dashboard")
@app_commands.checks.has_permissions(administrator=True)
async def ticket_config_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=make_ticket_config_embed(interaction.guild.id),
        view=TicketConfigDashboard(interaction.guild.id),
        ephemeral=True
    )


class DeveloperServerView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)


@bot.tree.command(
    name="developer-where",
    description="View the servers where the bot is installed (bot owner only)"
)
async def developer_where(interaction: discord.Interaction):
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ 只有 Bot 主人可以使用此指令！", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    guilds = bot.guilds
    embed = discord.Embed(
        title="🤖 Bot Server Manager",
        description=f"Bot 目前加入了 **{len(guilds)} 个服务器**。\n每个服务器的按钮可打开邀请链接。",
        color=discord.Color.blue()
    )

    view = DeveloperServerView()
    for guild in guilds[:25]:
        invite_url = None
        bot_member = guild.me

        if bot_member is not None:
            for channel in guild.text_channels:
                permissions = channel.permissions_for(bot_member)
                if not (permissions.view_channel and permissions.create_instant_invite):
                    continue
                try:
                    invite = await channel.create_invite(
                        max_age=3600, max_uses=0, unique=True,
                        reason=f"Server directory requested by bot owner {interaction.user}"
                    )
                    invite_url = invite.url
                    break
                except discord.HTTPException:
                    continue

        if invite_url:
            invite_status = "🔗 使用下方按钮加入服务器"
            view.add_item(
                discord.ui.Button(
                    label=f"Join {guild.name}"[:80],
                    style=discord.ButtonStyle.link,
                    url=invite_url
                )
            )
        else:
            invite_status = "⚠️ 无法生成邀请链接（检查 Bot 的频道查看及创建邀请权限）"

        embed.add_field(
            name=f"🌐 {guild.name}",
            value=(
                f"**Server ID:** `{guild.id}`\n"
                f"**Members:** {guild.member_count or 'Unknown'}\n"
                f"{invite_status}"
            ),
            inline=False
        )

    if not guilds:
        embed.description = "Bot 目前尚未加入任何服务器。"

    if len(guilds) > 25:
        embed.set_footer(text=f"目前显示前 25 个服务器，共 {len(guilds)} 个。")
    else:
        embed.set_footer(text="邀请链接有效期为 1 小时；仅 Bot 主人可查看此面板。")

    await interaction.followup.send(
        embed=embed,
        view=view if view.children else None,
        ephemeral=True
    )


async def is_bot_owner(interaction: discord.Interaction) -> bool:
    return await bot.is_owner(interaction.user)


@bot.tree.command(
    name="say",
    description="Send a message to a selected text channel"
)
@app_commands.check(is_bot_owner)
@app_commands.describe(
    channel="The channel where the bot should send the message",
    message="The message the bot should send"
)
async def say(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message: app_commands.Range[str, 1, 2000]
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used inside a server.", ephemeral=True
        )
        return

    bot_member = interaction.guild.me
    if bot_member is None:
        await interaction.response.send_message(
            "❌ Could not verify the bot's permissions.", ephemeral=True
        )
        return

    permissions = channel.permissions_for(bot_member)
    if not permissions.view_channel or not permissions.send_messages:
        await interaction.response.send_message(
            f"❌ I cannot send messages in {channel.mention}. "
            "Please check my View Channel and Send Messages permissions.",
            ephemeral=True
        )
        return

    try:
        await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ Discord denied permission to send a message in that channel.",
            ephemeral=True
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            "❌ The message could not be sent. Please try again.", ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"✅ Message sent to {channel.mention}.", ephemeral=True
    )


@say.error
async def say_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        message = "❌ 只有 Bot 主人可以使用 /say 指令。"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return
    raise error


@bot.tree.command(name="ticket-add", description="Add a member to this ticket")
@app_commands.describe(member="Member to add")
async def ticket_add(interaction, member: discord.Member):
    row = get_ticket(interaction.channel.id)
    if not row or not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message(
            "Staff only or ticket not found.", ephemeral=True
        )
        return

    await interaction.channel.set_permissions(
        member, view_channel=True, send_messages=True, read_message_history=True
    )
    await interaction.response.send_message(f"Added {member.mention}.")


@bot.tree.command(name="ticket-remove", description="Remove a member from this ticket")
@app_commands.describe(member="Member to remove")
async def ticket_remove(interaction, member: discord.Member):
    row = get_ticket(interaction.channel.id)
    if not row or not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message(
            "Staff only or ticket not found.", ephemeral=True
        )
        return

    if member.id == row[2]:
        await interaction.response.send_message(
            "You cannot remove the ticket owner.", ephemeral=True
        )
        return

    await interaction.channel.set_permissions(member, overwrite=None)
    await interaction.response.send_message(f"Removed {member.mention}.")


@bot.tree.command(name="transcript", description="Export this ticket's text transcript")
async def transcript(interaction):
    row = get_ticket(interaction.channel.id)
    if not row:
        await interaction.response.send_message(
            "This is not a ticket channel.", ephemeral=True
        )
        return

    if (
        interaction.user.id != row[2]
        and not staff_check(interaction.guild, interaction.user)
    ):
        await interaction.response.send_message(
            "You cannot export this ticket.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    lines = []
    async for message in interaction.channel.history(limit=None, oldest_first=True):
        lines.append(f"[{message.created_at}] {message.author}: {message.content}")

    content = "\n".join(lines)
    file = discord.File(
        io.BytesIO(content.encode("utf-8")),
        filename=f"{interaction.channel.name}-transcript.txt"
    )
    await interaction.followup.send("Transcript exported.", file=file, ephemeral=True)


# =====================================
# SERVER LANGUAGE COMMAND
# =====================================

@bot.tree.command(name="language", description="Change the bot language for this server")
@app_commands.describe(language="Choose the language for the entire server")
@app_commands.choices(language=[
    app_commands.Choice(name="English", value="en"),
    app_commands.Choice(name="中文（简体）", value="zh"),
    app_commands.Choice(name="Bahasa Melayu", value="ms"),
    app_commands.Choice(name="Deutsch", value="de"),
    app_commands.Choice(name="हिन्दी", value="hi"),
    app_commands.Choice(name="Português (Brasil)", value="pt-BR")
])
@app_commands.checks.has_permissions(administrator=True)
async def language(interaction: discord.Interaction, language: app_commands.Choice[str]):
    set_server_language(interaction.guild.id, language.value)
    await interaction.response.send_message(
        tr(interaction.guild.id, "language_saved", language=LANGUAGES[language.value]),
        ephemeral=True
    )

# =====================================
# GIVEAWAY SYSTEM
# =====================================

_DURATION_PATTERN = re.compile(
    r"^\s*(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours|d|day|days|w|week|weeks)\s*$",
    re.IGNORECASE
)


def parse_giveaway_duration(value):
    match = _DURATION_PATTERN.fullmatch(value or "")
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    factors = {
        "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
        "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
        "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
        "d": 86400, "day": 86400, "days": 86400,
        "w": 604800, "week": 604800, "weeks": 604800
    }
    seconds = amount * factors[unit]
    if amount < 1 or seconds > 30 * 86400:
        return None
    return seconds


def get_giveaway(giveaway_id):
    con = database()
    cur = con.cursor()
    cur.execute("SELECT * FROM giveaways WHERE giveaway_id=?", (giveaway_id,))
    row = cur.fetchone()
    con.close()
    if not row:
        return None
    keys = ["giveaway_id", "guild_id", "channel_id", "message_id", "host_id",
            "prize", "description", "winner_count", "ends_at", "status", "winner_ids"]
    return dict(zip(keys, row))


def giveaway_entry_count(giveaway_id):
    con = database()
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=?", (giveaway_id,))
    count = cur.fetchone()[0]
    con.close()
    return count


def make_giveaway_embed(giveaway, ended=False, winners=None):
    count = giveaway_entry_count(giveaway["giveaway_id"])
    if ended:
        winner_ids = winners if winners is not None else json.loads(giveaway.get("winner_ids") or "[]")
        winner_text = ", ".join(f"<@{uid}>" for uid in winner_ids) if winner_ids else "No valid entries."
        status_line = f"**Ended:** <t:{giveaway['ends_at']}:R> (<t:{giveaway['ends_at']}:F>)"
        action_line = "**Giveaway ended**"
    else:
        winner_text = str(giveaway["winner_count"])
        status_line = f"**Ends:** <t:{giveaway['ends_at']}:R> (<t:{giveaway['ends_at']}:F>)"
        action_line = "Click 🎉 Enter Giveaway to participate."

    description = giveaway["description"] or ("Giveaway results" if ended else "Join the giveaway!")
    description += (
        f"\n\n{status_line}"
        f"\n**Hosted by:** <@{giveaway['host_id']}>"
        f"\n**Entries:** {count}"
        f"\n**Winners:** {winner_text}"
    )
    if not ended:
        description += f"\n\n{action_line}"

    embed = discord.Embed(
        title=f"🎉 {giveaway['prize']}",
        description=description,
        color=discord.Color.dark_grey() if ended else discord.Color.blurple()
    )
    embed.set_footer(text=f"Giveaway ID: {giveaway['giveaway_id']}")
    return embed


class GiveawayEntryView(discord.ui.View):
    def __init__(self, giveaway_id):
        super().__init__(timeout=None)
        self.giveaway_id = giveaway_id

        enter_button = discord.ui.Button(
            label="Enter Giveaway", emoji="🎉", style=discord.ButtonStyle.primary,
            custom_id=f"giveaway:enter:{giveaway_id}"
        )
        enter_button.callback = self.enter_callback
        self.add_item(enter_button)

        leave_button = discord.ui.Button(
            label="Leave Giveaway", emoji="↩️", style=discord.ButtonStyle.secondary,
            custom_id=f"giveaway:leave:{giveaway_id}"
        )
        leave_button.callback = self.leave_callback
        self.add_item(leave_button)

    async def _refresh_giveaway_message(self, interaction, giveaway):
        try:
            channel = interaction.client.get_channel(giveaway["channel_id"])
            if channel and giveaway["message_id"]:
                message = await channel.fetch_message(giveaway["message_id"])
                await message.edit(embed=make_giveaway_embed(giveaway), view=self)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    async def enter_callback(self, interaction: discord.Interaction):
        giveaway = get_giveaway(self.giveaway_id)
        if not giveaway or giveaway["status"] != "active":
            await interaction.response.send_message("This giveaway has already ended.", ephemeral=True)
            return
        if int(datetime.datetime.now(datetime.timezone.utc).timestamp()) >= giveaway["ends_at"]:
            await interaction.response.send_message("This giveaway has ended.", ephemeral=True)
            return

        con = database()
        cur = con.cursor()
        cur.execute(
            "INSERT OR IGNORE INTO giveaway_entries (giveaway_id, user_id, entered_at) VALUES (?, ?, ?)",
            (self.giveaway_id, interaction.user.id, int(datetime.datetime.now(datetime.timezone.utc).timestamp()))
        )
        added = cur.rowcount > 0
        con.commit()
        con.close()

        if added:
            await interaction.response.send_message("✅ You joined the giveaway! Good luck!", ephemeral=True)
        else:
            await interaction.response.send_message("You have already entered this giveaway.", ephemeral=True)

        if added:
            await self._refresh_giveaway_message(interaction, giveaway)

    async def leave_callback(self, interaction: discord.Interaction):
        giveaway = get_giveaway(self.giveaway_id)
        if not giveaway or giveaway["status"] != "active":
            await interaction.response.send_message("This giveaway has already ended.", ephemeral=True)
            return
        if int(datetime.datetime.now(datetime.timezone.utc).timestamp()) >= giveaway["ends_at"]:
            await interaction.response.send_message("This giveaway has ended.", ephemeral=True)
            return

        con = database()
        cur = con.cursor()
        cur.execute(
            "DELETE FROM giveaway_entries WHERE giveaway_id=? AND user_id=?",
            (self.giveaway_id, interaction.user.id)
        )
        removed = cur.rowcount > 0
        con.commit()
        con.close()

        if removed:
            await interaction.response.send_message("↩️ You have left the giveaway.", ephemeral=True)
            await self._refresh_giveaway_message(interaction, giveaway)
        else:
            await interaction.response.send_message("You are not entered in this giveaway.", ephemeral=True)


class GiveawaySummaryView(discord.ui.View):
    def __init__(self, giveaway_id):
        super().__init__(timeout=None)
        self.giveaway_id = giveaway_id
        button = discord.ui.Button(
            label="Giveaway Summary", style=discord.ButtonStyle.secondary,
            custom_id=f"giveaway:summary:{giveaway_id}"
        )
        button.callback = self.show_summary
        self.add_item(button)

    async def show_summary(self, interaction: discord.Interaction):
        giveaway = get_giveaway(self.giveaway_id)
        if not giveaway:
            await interaction.response.send_message("Giveaway summary not found.", ephemeral=True)
            return
        winners = json.loads(giveaway.get("winner_ids") or "[]")
        winner_text = ", ".join(f"<@{uid}>" for uid in winners) if winners else "No valid entries."
        summary = discord.Embed(
            title=f"🎉 {giveaway['prize']}",
            description=(
                f"**Ended:** <t:{giveaway['ends_at']}:R> (<t:{giveaway['ends_at']}:F>)\n"
                f"**Hosted by:** <@{giveaway['host_id']}>\n"
                f"**Entries:** {giveaway_entry_count(self.giveaway_id)}\n"
                f"**Winners:** {winner_text}"
            ),
            color=discord.Color.blurple()
        )
        summary.set_footer(text=f"Giveaway ID: {self.giveaway_id}")
        await interaction.response.send_message(embed=summary, ephemeral=True)


class GiveawayCreateModal(discord.ui.Modal, title="Create a Giveaway"):
    duration = discord.ui.TextInput(
        label="Duration", placeholder="e.g. 10m, 2h, 1d", max_length=30
    )
    winner_count = discord.ui.TextInput(
        label="Number of Winners", default="1", max_length=2
    )
    prize = discord.ui.TextInput(
        label="Prize", placeholder="What can participants win?", max_length=100
    )
    description = discord.ui.TextInput(
        label="Description", placeholder="Optional giveaway details", required=False,
        style=discord.TextStyle.paragraph, max_length=1000
    )

    async def on_submit(self, interaction: discord.Interaction):
        seconds = parse_giveaway_duration(self.duration.value)
        if seconds is None:
            await interaction.response.send_message(
                "Invalid duration. Use formats such as `10m`, `2h`, `1d` or `1w` (maximum 30 days).",
                ephemeral=True
            )
            return
        try:
            winners = int(self.winner_count.value.strip())
            if not 1 <= winners <= 20:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "Number of winners must be between 1 and 20.", ephemeral=True
            )
            return
        if not self.prize.value.strip():
            await interaction.response.send_message("Please enter a prize.", ephemeral=True)
            return
        if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            await interaction.response.send_message("Use this command in a server text channel.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        giveaway_id = uuid.uuid4().hex[:10]
        ends_at = int(datetime.datetime.now(datetime.timezone.utc).timestamp()) + seconds
        con = database()
        cur = con.cursor()
        cur.execute(
            """INSERT INTO giveaways
            (giveaway_id, guild_id, channel_id, host_id, prize, description, winner_count, ends_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (giveaway_id, interaction.guild.id, interaction.channel.id, interaction.user.id,
             self.prize.value.strip(), self.description.value.strip(), winners, ends_at)
        )
        con.commit()
        con.close()

        giveaway = get_giveaway(giveaway_id)
        view = GiveawayEntryView(giveaway_id)
        message = await interaction.channel.send(embed=make_giveaway_embed(giveaway), view=view)
        con = database()
        cur = con.cursor()
        cur.execute("UPDATE giveaways SET message_id=? WHERE giveaway_id=?", (message.id, giveaway_id))
        con.commit()
        con.close()
        await interaction.followup.send(
            f"✅ Giveaway created successfully! ID: `{giveaway_id}`", ephemeral=True
        )


async def finish_giveaway(giveaway_id, force=False):
    giveaway = get_giveaway(giveaway_id)
    if not giveaway or giveaway["status"] != "active":
        return False
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    if not force and now < giveaway["ends_at"]:
        return False

    con = database()
    cur = con.cursor()
    cur.execute("SELECT user_id FROM giveaway_entries WHERE giveaway_id=?", (giveaway_id,))
    entrants = [row[0] for row in cur.fetchall()]
    con.close()
    winners = random.sample(entrants, min(giveaway["winner_count"], len(entrants))) if entrants else []

    con = database()
    cur = con.cursor()
    cur.execute(
        "UPDATE giveaways SET status='ended', winner_ids=? WHERE giveaway_id=? AND status='active'",
        (json.dumps(winners), giveaway_id)
    )
    changed = cur.rowcount > 0
    con.commit()
    con.close()
    if not changed:
        return False

    giveaway = get_giveaway(giveaway_id)
    channel = bot.get_channel(giveaway["channel_id"])
    if channel:
        try:
            if giveaway["message_id"]:
                message = await channel.fetch_message(giveaway["message_id"])
                await message.edit(
                    embed=make_giveaway_embed(giveaway, ended=True, winners=winners),
                    view=GiveawaySummaryView(giveaway_id)
                )
            if winners:
                mentions = ", ".join(f"<@{uid}>" for uid in winners)
                await channel.send(f"🎉 Congratulations {mentions}! You won **{giveaway['prize']}**!")
            else:
                await channel.send(f"The giveaway for **{giveaway['prize']}** has ended, but there were no entries.")
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
    return True


@tasks.loop(seconds=15)
async def giveaway_end_checker():
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

    def _fetch_due():
        con = database()
        try:
            cur = con.cursor()
            cur.execute(
                "SELECT giveaway_id FROM giveaways WHERE status='active' AND ends_at<=?",
                (now,)
            )
            return [row[0] for row in cur.fetchall()]
        finally:
            con.close()

    due = await asyncio.to_thread(_fetch_due)
    for giveaway_id in due:
        try:
            await finish_giveaway(giveaway_id)
        except Exception as error:
            print(f"Giveaway ending error ({giveaway_id}): {error}")


@giveaway_end_checker.before_loop
async def before_giveaway_end_checker():
    await bot.wait_until_ready()


@bot.tree.command(name="giveaway-create", description="Open the giveaway creation form")
@app_commands.checks.has_permissions(manage_guild=True)
async def giveaway_create(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    await interaction.response.send_modal(GiveawayCreateModal())


@bot.tree.command(name="giveaway-end", description="End an active giveaway early")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(giveaway_id="The giveaway ID shown in its embed")
async def giveaway_end(interaction: discord.Interaction, giveaway_id: str):
    giveaway = get_giveaway(giveaway_id.strip())
    if not giveaway or giveaway["guild_id"] != interaction.guild.id:
        await interaction.response.send_message("Giveaway not found in this server.", ephemeral=True)
        return
    if giveaway["status"] != "active":
        await interaction.response.send_message("This giveaway has already ended.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    ended = await finish_giveaway(giveaway_id.strip(), force=True)
    await interaction.followup.send("✅ Giveaway ended." if ended else "Could not end this giveaway.", ephemeral=True)


# =====================================
# RESTORE VIEWS
# =====================================

async def restore_views():
    # Persistent help-center components (Home / Commands / FAQ / Setup).
    bot.add_view(HelpMenuView())
    bot.add_view(FAQDirectoryView())
    bot.add_view(FAQAnswerView())

    bot.add_view(TicketControls())
    bot.add_view(ClosedTicketControls())

    con = database()
    cur = con.cursor()
    cur.execute("SELECT rowid, guild_id, message_id, categories FROM panels")
    rows = cur.fetchall()
    con.close()

    for panel_rowid, guild_id, message_id, raw_categories in rows:
        try:
            panel_categories = json.loads(raw_categories) if raw_categories else get_settings(guild_id)["categories"]
            if not panel_categories:
                panel_categories = get_settings(guild_id)["categories"]
        except (TypeError, json.JSONDecodeError):
            panel_categories = get_settings(guild_id)["categories"]
        bot.add_view(TicketPanel(guild_id, categories=panel_categories), message_id=message_id)

    cur = database().cursor()
    cur.execute("SELECT giveaway_id FROM giveaways WHERE status='active'")
    active_giveaways = [row[0] for row in cur.fetchall()]
    cur.connection.close()
    for giveaway_id in active_giveaways:
        view = GiveawayEntryView(giveaway_id)
        bot.add_view(view)
        giveaway = get_giveaway(giveaway_id)
        if giveaway and giveaway.get("message_id"):
            try:
                channel = bot.get_channel(giveaway["channel_id"])
                if channel is None:
                    channel = await bot.fetch_channel(giveaway["channel_id"])
                message = await channel.fetch_message(giveaway["message_id"])
                await message.edit(embed=make_giveaway_embed(giveaway), view=view)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    cur = database().cursor()
    cur.execute("SELECT giveaway_id FROM giveaways WHERE status='ended' ORDER BY ends_at DESC LIMIT 100")
    ended_giveaways = [row[0] for row in cur.fetchall()]
    cur.connection.close()
    for giveaway_id in ended_giveaways:
        bot.add_view(GiveawaySummaryView(giveaway_id))


# =====================================
# SLASH COMMAND NAME LOCALIZATION
# =====================================

def apply_command_localizations():
    locale_names = {
        "help": {"chinese_cn": "帮助", "malay": "bantuan", "german": "hilfe", "hindi": "मदद", "portuguese_br": "ajuda"},
        "invite": {"chinese_cn": "邀请", "malay": "jemput", "german": "einladen", "hindi": "आमंत्रित", "portuguese_br": "convidar"},
        "open": {"chinese_cn": "开启", "malay": "buka", "german": "oeffnen", "hindi": "खोलें", "portuguese_br": "abrir"},
        "claim": {"chinese_cn": "认领", "malay": "tuntut", "german": "beanspruchen", "hindi": "दावा", "portuguese_br": "reivindicar"},
        "close": {"chinese_cn": "关闭", "malay": "tutup", "german": "schliessen", "hindi": "बंद", "portuguese_br": "fechar"},
        "ticket-config": {"chinese_cn": "工单配置", "malay": "konfigurasi-tiket", "german": "ticket-konfiguration", "hindi": "टिकट-सेटिंग", "portuguese_br": "configurar-ticket"},
        "setup": {"chinese_cn": "设置", "malay": "tetapan", "german": "einstellungen", "hindi": "सेटअप", "portuguese_br": "configurar"},
        "panel": {"chinese_cn": "面板", "malay": "panel", "german": "panel", "hindi": "पैनल", "portuguese_br": "painel"},
        "say": {"chinese_cn": "说话", "malay": "hantar-mesej", "german": "sagen", "hindi": "कहें", "portuguese_br": "dizer"},
        "ticket-add": {"chinese_cn": "添加成员", "malay": "tambah-ahli", "german": "mitglied-hinzufuegen", "hindi": "सदस्य-जोड़ें", "portuguese_br": "adicionar-membro"},
        "ticket-remove": {"chinese_cn": "移除成员", "malay": "buang-ahli", "german": "mitglied-entfernen", "hindi": "सदस्य-हटाएं", "portuguese_br": "remover-membro"},
        "transcript": {"chinese_cn": "导出记录", "malay": "eksport-rekod", "german": "protokoll-exportieren", "hindi": "रिकॉर्ड-निर्यात", "portuguese_br": "exportar-registro"},
        "language": {"chinese_cn": "语言", "malay": "bahasa", "german": "sprache", "hindi": "भाषा", "portuguese_br": "idioma"}
    }

    for command_name, translations in locale_names.items():
        command = bot.tree.get_command(command_name)
        if command is None:
            continue
        localized = {}
        for locale_key, translated_name in translations.items():
            locale = getattr(discord.Locale, locale_key, None)
            if locale is not None:
                localized[locale] = translated_name
        if localized:
            command.name_localizations = localized

# =====================================
# STARTUP
# =====================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    print("Ticket System is online.")

if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True).start()
    bot.run(TOKEN)
