import discord
from discord.ext import commands
from discord import app_commands
import sqlite3
import datetime
import io
import re
import json
import os
import threading
from flask import Flask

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

bot = commands.Bot(command_prefix="!", intents=intents)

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
    app.run(host="0.0.0.0", port=port)

# =====================================
# DATABASE
# =====================================

def database():
    return sqlite3.connect(DB)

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

    # Safe migration for existing databases created by older bot versions.
    cur.execute("PRAGMA table_info(settings)")
    columns = [row[1] for row in cur.fetchall()]
    if "language" not in columns:
        cur.execute("ALTER TABLE settings ADD COLUMN language TEXT DEFAULT 'en'")
    if "staff_roles" not in columns:
        cur.execute("ALTER TABLE settings ADD COLUMN staff_roles TEXT DEFAULT '[]'")

    cur.execute("SELECT guild_id, staff_role, staff_roles FROM settings")
    for guild_id, legacy_role, saved_roles in cur.fetchall():
        try:
            role_ids = json.loads(saved_roles or "[]")
            if not isinstance(role_ids, list):
                role_ids = []
        except (json.JSONDecodeError, TypeError):
            role_ids = []
        valid_ids = [int(x) for x in role_ids if str(x).isdigit()]
        if legacy_role and int(legacy_role) not in valid_ids:
            valid_ids.append(int(legacy_role))
        cur.execute(
            "UPDATE settings SET staff_roles=? WHERE guild_id=?",
            (json.dumps(sorted(set(valid_ids))), guild_id)
        )

    con.commit()
    con.close()

def get_settings(guild_id):
    con = database()
    cur = con.cursor()

    cur.execute(
        "SELECT * FROM settings WHERE guild_id=?",
        (guild_id,)
    )

    row = cur.fetchone()

    if row is None:
        cur.execute(
            "INSERT INTO settings (guild_id) VALUES (?)",
            (guild_id,)
        )
        con.commit()

        cur.execute(
            "SELECT * FROM settings WHERE guild_id=?",
            (guild_id,)
        )
        row = cur.fetchone()

    try:
        categories = json.loads(row[4]) if row[4] else DEFAULT_CATEGORIES.copy()

        if not isinstance(categories, list) or not categories:
            categories = DEFAULT_CATEGORIES.copy()

        categories = [
            str(item).strip()
            for item in categories
            if str(item).strip()
        ]

        if not categories or len(categories) > 25:
            categories = DEFAULT_CATEGORIES.copy()

    except (json.JSONDecodeError, TypeError):
        categories = DEFAULT_CATEGORIES.copy()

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
        "log_channel": row[6] or 0,
        "parent_category": row[7] or 0,
        "ticket_limit": row[8] or 1,
        "language": (row[9] if len(row) > 9 and row[9] else "en"),
        "staff_roles": []
    }

    try:
        saved_roles = json.loads(row[10] or "[]") if len(row) > 10 else []
        if isinstance(saved_roles, list):
            result["staff_roles"] = sorted(set(int(x) for x in saved_roles if str(x).isdigit()))
    except (json.JSONDecodeError, TypeError, ValueError):
        result["staff_roles"] = []

    if not result["staff_roles"] and result["staff_role"]:
        result["staff_roles"] = [int(result["staff_role"])]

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
    "en": {"language_saved": "✅ Server bot language changed to **{language}**.", "language_title": "Choose Bot Language", "language_desc": "Select a language for this entire server.", "setup_title": "Ticket System Dashboard", "setup_desc": "Configure your ticket system below.\n\n⚙️ **Edit Panel** — Change title, description, color and categories.\n\n🛠️ **Ticket Config** — Configure staff role, log channel, ticket category and ticket limit.\n\n📢 **Publish Panel** — Use /panel.", "config_saved": "✅ Ticket configuration saved.", "admin_only": "Administrator permission required."},
    "zh": {"language_saved": "✅ 此服务器的机器人语言已更改为 **{language}**。", "language_title": "选择机器人语言", "language_desc": "为整个服务器选择机器人显示语言。", "setup_title": "Ticket 系统设置面板", "setup_desc": "在下方管理 Ticket 系统。\n\n⚙️ **编辑面板** — 修改标题、说明、颜色和分类。\n\n🛠️ **Ticket 配置** — 设置工作人员身份组、日志频道、Ticket 分类及数量限制。\n\n📢 **发布面板** — 使用 /panel。", "config_saved": "✅ Ticket 配置已保存。", "admin_only": "需要服务器管理员权限。"},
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
        "categories", "staff_role", "staff_roles",
        "log_channel", "parent_category",
        "ticket_limit", "language"
    ]

    if column not in allowed:
        return

    con = database()
    cur = con.cursor()

    cur.execute(
        "INSERT OR IGNORE INTO settings (guild_id) VALUES (?)",
        (guild_id,)
    )

    cur.execute(
        f"UPDATE settings SET {column}=? WHERE guild_id=?",
        (value, guild_id)
    )

    con.commit()
    con.close()

def get_ticket(channel_id):
    con = database()
    cur = con.cursor()

    cur.execute(
        "SELECT * FROM tickets WHERE channel_id=?",
        (channel_id,)
    )

    result = cur.fetchone()
    con.close()

    return result

def staff_check(guild, member):
    if member.guild_permissions.administrator:
        return True

    s = get_settings(guild.id)
    role_ids = set(s.get("staff_roles", []))
    if not role_ids and s.get("staff_role"):
        role_ids.add(int(s["staff_role"]))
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

# =====================================
# EMBED
# =====================================

def make_embed(title, description, color):
    try:
        color_value = int(color.replace("#", ""), 16)
    except (ValueError, AttributeError):
        color_value = 0x3498DB

    return discord.Embed(
        title=title,
        description=description,
        color=color_value
    )

# =====================================
# EDIT PANEL MODAL
# =====================================

class EditPanelModal(discord.ui.Modal):
    def __init__(self, guild_id):
        super().__init__(title="Edit Ticket Panel")

        self.guild_id = guild_id
        s = get_settings(guild_id)

        self.panel_title = discord.ui.TextInput(
            label="Panel Title",
            default=s["title"],
            max_length=100
        )

        self.panel_description = discord.ui.TextInput(
            label="Panel Description",
            default=s["description"],
            style=discord.TextStyle.paragraph,
            max_length=1000
        )

        self.panel_color = discord.ui.TextInput(
            label="Embed Color (HEX)",
            default=s["color"],
            max_length=7
        )

        self.categories = discord.ui.TextInput(
            label="Categories (separate with commas)",
            default=", ".join(s["categories"]),
            max_length=500
        )

        self.add_item(self.panel_title)
        self.add_item(self.panel_description)
        self.add_item(self.panel_color)
        self.add_item(self.categories)

    async def on_submit(self, interaction):
        color = self.panel_color.value.strip()

        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            await interaction.response.send_message(
                "Invalid HEX color. Example: #3498DB",
                ephemeral=True
            )
            return

        categories = [
            item.strip()
            for item in self.categories.value.split(",")
            if item.strip()
        ]

        if not categories or len(categories) > 25:
            await interaction.response.send_message(
                "Please enter between 1 and 25 categories.",
                ephemeral=True
            )
            return

        if any(len(item) > 100 for item in categories):
            await interaction.response.send_message(
                "Each category must be 100 characters or fewer.",
                ephemeral=True
            )
            return

        update_setting(self.guild_id, "title", self.panel_title.value)
        update_setting(self.guild_id, "description", self.panel_description.value)
        update_setting(self.guild_id, "color", "#" + color.replace("#", ""))
        update_setting(self.guild_id, "categories", json.dumps(categories))

        await interaction.response.send_message(
            "Ticket panel settings saved!",
            ephemeral=True
        )

class TicketLimitModal(discord.ui.Modal, title="Ticket Limit"):
    def __init__(self, guild_id):
        super().__init__()
        self.guild_id = guild_id
        self.limit = discord.ui.TextInput(
            label="Maximum open tickets per member (1-10)",
            default=str(get_settings(guild_id)["ticket_limit"]),
            min_length=1,
            max_length=2
        )
        self.add_item(self.limit)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(self.limit.value.strip())
            if not 1 <= value <= 10:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Enter a whole number from 1 to 10.", ephemeral=True)
            return
        update_setting(self.guild_id, "ticket_limit", value)
        await interaction.response.send_message(
            tr(self.guild_id, "config_saved") + f"\nTicket limit: **{value}**",
            ephemeral=True
        )


class StaffRoleAddSelect(discord.ui.RoleSelect):
    def __init__(self, guild_id):
        super().__init__(placeholder="Select staff role(s) to add (up to 25 each time)", min_values=1, max_values=25)
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        settings = get_settings(self.guild_id)
        role_ids = set(settings.get("staff_roles", []))
        role_ids.update(role.id for role in self.values)
        update_setting(self.guild_id, "staff_roles", json.dumps(sorted(role_ids)))
        update_setting(self.guild_id, "staff_role", min(role_ids) if role_ids else 0)
        names = ", ".join(role.name for role in self.values)
        await interaction.response.send_message(
            f"Added: **{discord.utils.escape_markdown(names)}**\n"
            f"Total staff roles: **{len(role_ids)}**. You can add another batch.",
            ephemeral=True
        )


class AddStaffRolesView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=180)
        self.add_item(StaffRoleAddSelect(guild_id))


class StaffRoleRemoveSelect(discord.ui.Select):
    def __init__(self, guild_id, roles):
        options = [discord.SelectOption(label=role.name[:100], value=str(role.id)) for role in roles[:25]]
        super().__init__(placeholder="Select staff role(s) to remove", min_values=1, max_values=len(options), options=options)
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        settings = get_settings(self.guild_id)
        remove_ids = {int(value) for value in self.values}
        role_ids = [rid for rid in settings.get("staff_roles", []) if rid not in remove_ids]
        update_setting(self.guild_id, "staff_roles", json.dumps(role_ids))
        update_setting(self.guild_id, "staff_role", min(role_ids) if role_ids else 0)
        await interaction.response.send_message(
            f"Removed {len(remove_ids)} role(s). Remaining staff roles: {len(role_ids)}.",
            ephemeral=True
        )


class RemoveStaffRolesView(discord.ui.View):
    def __init__(self, guild: discord.Guild, guild_id: int):
        super().__init__(timeout=180)
        roles = [guild.get_role(rid) for rid in get_settings(guild_id).get("staff_roles", [])]
        roles = [role for role in roles if role is not None]
        if roles:
            self.add_item(StaffRoleRemoveSelect(guild_id, roles))


class LogChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, guild_id):
        super().__init__(placeholder="Choose the ticket log text channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        channel = self.values[0]
        update_setting(self.guild_id, "log_channel", channel.id)
        await interaction.response.send_message(f"Ticket log channel set to {channel.mention}.", ephemeral=True)


class ParentCategorySelect(discord.ui.ChannelSelect):
    def __init__(self, guild_id):
        super().__init__(placeholder="Choose the parent ticket category", channel_types=[discord.ChannelType.category], min_values=1, max_values=1)
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        category = self.values[0]
        update_setting(self.guild_id, "parent_category", category.id)
        await interaction.response.send_message(f"Ticket category set to **{discord.utils.escape_markdown(category.name)}**.", ephemeral=True)


class TicketConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(tr(interaction.guild.id, "admin_only"), ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Staff Roles", style=discord.ButtonStyle.primary, emoji="➕")
    async def add_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Select up to 25 roles. Repeat to add more batches.",
            view=AddStaffRolesView(interaction.guild.id), ephemeral=True
        )

    @discord.ui.button(label="Remove Staff Roles", style=discord.ButtonStyle.secondary, emoji="➖")
    async def remove_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = RemoveStaffRolesView(interaction.guild, interaction.guild.id)
        if not view.children:
            await interaction.response.send_message("No staff roles are configured.", ephemeral=True)
            return
        await interaction.response.send_message("Select roles to remove:", view=view, ephemeral=True)

    @discord.ui.button(label="Select Log Channel", style=discord.ButtonStyle.secondary, emoji="🧾")
    async def select_log_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = discord.ui.View(timeout=180)
        view.add_item(LogChannelSelect(interaction.guild.id))
        await interaction.response.send_message("Choose a log channel:", view=view, ephemeral=True)

    @discord.ui.button(label="Select Ticket Category", style=discord.ButtonStyle.secondary, emoji="📁")
    async def select_parent_category(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = discord.ui.View(timeout=180)
        view.add_item(ParentCategorySelect(interaction.guild.id))
        await interaction.response.send_message("Choose a category channel:", view=view, ephemeral=True)

    @discord.ui.button(label="Set Ticket Limit", style=discord.ButtonStyle.primary, emoji="🔢")
    async def set_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketLimitModal(interaction.guild.id))

    @discord.ui.button(label="View Current Config", style=discord.ButtonStyle.success, emoji="📋")
    async def view_config(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = get_settings(interaction.guild.id)
        role_mentions = [role.mention for rid in settings["staff_roles"] if (role := interaction.guild.get_role(rid))]
        log_channel = interaction.guild.get_channel(settings["log_channel"])
        parent = interaction.guild.get_channel(settings["parent_category"])
        embed = discord.Embed(title="Current Ticket Configuration", color=discord.Color.blue())
        embed.add_field(name="Staff Roles", value=", ".join(role_mentions) if role_mentions else "None", inline=False)
        embed.add_field(name="Log Channel", value=log_channel.mention if log_channel else "Not set", inline=False)
        embed.add_field(name="Ticket Category", value=parent.name if parent else "Not set", inline=False)
        embed.add_field(name="Open Ticket Limit", value=str(settings["ticket_limit"]), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


# =====================================
# SETUP DASHBOARD
# =====================================

class SetupDashboard(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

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
            "Configure staff roles, log channel, ticket category and ticket limit below.",
            view=TicketConfigView(interaction.guild),
            ephemeral=True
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
        label="Claim",
        style=discord.ButtonStyle.primary,
        emoji="🙋",
        custom_id="ticket:claim"
    )
    async def claim(self, interaction, button):
        row = get_ticket(interaction.channel.id)

        if not row:
            await interaction.response.send_message(
                "Ticket not found.",
                ephemeral=True
            )
            return

        if not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message(
                "Staff only.",
                ephemeral=True
            )
            return

        if row[4] != 0:
            await interaction.response.send_message(
                "This ticket has already been claimed.",
                ephemeral=True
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

        await interaction.response.send_message(
            f"Ticket claimed by {interaction.user.mention}."
        )

        await send_log(
            interaction.guild,
            "Ticket Claimed",
            f"{interaction.channel.mention} claimed by {interaction.user.mention}"
        )

    @discord.ui.button(
        label="Close",
        style=discord.ButtonStyle.danger,
        emoji="🔒",
        custom_id="ticket:close"
    )
    async def close(self, interaction, button):
        row = get_ticket(interaction.channel.id)

        if not row:
            await interaction.response.send_message(
                "Ticket not found.",
                ephemeral=True
            )
            return

        owner_id = row[2]

        if (
            interaction.user.id != owner_id
            and not staff_check(interaction.guild, interaction.user)
        ):
            await interaction.response.send_message(
                "You cannot close this ticket.",
                ephemeral=True
            )
            return

        owner = interaction.guild.get_member(owner_id)

        if owner:
            await interaction.channel.set_permissions(
                owner,
                send_messages=False
            )

        con = database()
        cur = con.cursor()

        cur.execute(
            "UPDATE tickets SET status='closed' WHERE channel_id=?",
            (interaction.channel.id,)
        )

        con.commit()
        con.close()

        await interaction.response.send_message("Ticket closed.")

        await send_log(
            interaction.guild,
            "Ticket Closed",
            f"{interaction.channel.mention} closed by {interaction.user.mention}"
        )

    @discord.ui.button(
        label="Reopen",
        style=discord.ButtonStyle.success,
        emoji="🔓",
        custom_id="ticket:reopen"
    )
    async def reopen(self, interaction, button):
        row = get_ticket(interaction.channel.id)

        if not row:
            await interaction.response.send_message(
                "Ticket not found.",
                ephemeral=True
            )
            return

        if not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message(
                "Staff only.",
                ephemeral=True
            )
            return

        owner = interaction.guild.get_member(row[2])

        if owner:
            await interaction.channel.set_permissions(
                owner,
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )

        con = database()
        cur = con.cursor()

        cur.execute(
            "UPDATE tickets SET status='open' WHERE channel_id=?",
            (interaction.channel.id,)
        )

        con.commit()
        con.close()

        await interaction.response.send_message("Ticket reopened.")

        await send_log(
            interaction.guild,
            "Ticket Reopened",
            f"{interaction.channel.mention} reopened by {interaction.user.mention}"
        )

    @discord.ui.button(
        label="Delete",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="ticket:delete"
    )
    async def delete(self, interaction, button):
        row = get_ticket(interaction.channel.id)

        if not row:
            await interaction.response.send_message(
                "Ticket not found.",
                ephemeral=True
            )
            return

        if not staff_check(interaction.guild, interaction.user):
            await interaction.response.send_message(
                "Staff only.",
                ephemeral=True
            )
            return

        channel = interaction.channel

        await interaction.response.send_message(
            "Deleting ticket in 5 seconds..."
        )

        await send_log(
            interaction.guild,
            "Ticket Deleted",
            f"{channel.name} deleted by {interaction.user.mention}"
        )

        await discord.utils.sleep_until(
            discord.utils.utcnow() + datetime.timedelta(seconds=5)
        )

        con = database()
        cur = con.cursor()

        cur.execute(
            "DELETE FROM tickets WHERE channel_id=?",
            (channel.id,)
        )

        con.commit()
        con.close()

        await channel.delete(reason="Ticket deleted by staff")

# =====================================
# TICKET PANEL
# =====================================

class TicketPanel(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=None)

        categories = get_settings(guild_id)["categories"]

        options = [
            discord.SelectOption(label=c, value=c)
            for c in categories
        ]

        self.add_item(TicketCategorySelect(options))

class TicketCategorySelect(discord.ui.Select):
    def __init__(self, options):
        super().__init__(
            placeholder="Choose a ticket category...",
            options=options,
            custom_id="ticket:category"
        )

    async def callback(self, interaction):
        guild = interaction.guild
        member = interaction.user
        category = self.values[0]

        s = get_settings(guild.id)

        con = database()
        cur = con.cursor()

        cur.execute(
            """
            SELECT COUNT(*) FROM tickets
            WHERE guild_id=? AND owner_id=? AND status='open'
            """,
            (guild.id, member.id)
        )

        count = cur.fetchone()[0]
        con.close()

        if count >= s["ticket_limit"]:
            await interaction.response.send_message(
                "You have reached your open ticket limit.",
                ephemeral=True
            )
            return

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=False
            ),
            member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True
            )
        }

        for staff_role_id in s.get("staff_roles", []):
            staff_role = guild.get_role(staff_role_id)
            if staff_role:
                overwrites[staff_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True
                )

        parent = guild.get_channel(s["parent_category"])

        if not isinstance(parent, discord.CategoryChannel):
            parent = None

        channel_name = (
            "ticket-" + re.sub(
                r"[^a-z0-9-]",
                "-",
                member.name.lower()
            )[:80]
        )

        channel = await guild.create_text_channel(
            name=channel_name,
            overwrites=overwrites,
            category=parent,
            topic=f"Ticket owner: {member.id} | Category: {category}"
        )

        con = database()
        cur = con.cursor()

        cur.execute(
            """
            INSERT INTO tickets
            (channel_id, guild_id, owner_id, category)
            VALUES (?, ?, ?, ?)
            """,
            (channel.id, guild.id, member.id, category)
        )

        con.commit()
        con.close()

        embed = discord.Embed(
            title="Ticket Created",
            description=(
                f"Welcome {member.mention}!\n\n"
                f"**Category:** {category}\n"
                "Please describe your issue."
            ),
            color=discord.Color.blue()
        )

        await channel.send(
            content=member.mention,
            embed=embed,
            view=TicketControls()
        )

        await interaction.response.send_message(
            f"Your ticket has been created: {channel.mention}",
            ephemeral=True
        )

        await send_log(
            guild,
            "Ticket Created",
            f"{channel.mention}\nOwner: {member.mention}\nCategory: {category}"
        )

# =====================================
# SLASH COMMANDS
# =====================================

@bot.tree.command(
    name="setup",
    description="Open the Ticket System dashboard"
)
@app_commands.checks.has_permissions(administrator=True)
async def setup(interaction):
    embed = discord.Embed(
        title=tr(interaction.guild.id, "setup_title"),
        description=tr(interaction.guild.id, "setup_desc"),
        color=discord.Color.blue()
    )

    await interaction.response.send_message(
        embed=embed,
        view=SetupDashboard(),
        ephemeral=True
    )

@bot.tree.command(
    name="panel",
    description="Publish the ticket panel"
)
@app_commands.checks.has_permissions(administrator=True)
async def panel(interaction):
    s = get_settings(interaction.guild.id)

    embed = make_embed(
        s["title"],
        s["description"],
        s["color"]
    )

    await interaction.response.send_message(
        embed=embed,
        view=TicketPanel(interaction.guild.id)
    )

    message = await interaction.original_response()

    con = database()
    cur = con.cursor()

    cur.execute(
        "INSERT INTO panels VALUES (?, ?, ?)",
        (interaction.guild.id, interaction.channel.id, message.id)
    )

    con.commit()
    con.close()

class DeveloperServerView(discord.ui.View):
    """Invite links for servers the bot is currently in."""
    def __init__(self):
        super().__init__(timeout=None)


@bot.tree.command(
    name="developer-where",
    description="View the servers where the bot is installed (bot owner only)"
)
async def developer_where(interaction: discord.Interaction):
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ 只有 Bot 主人可以使用此指令！",
            ephemeral=True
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
                        max_age=3600,
                        max_uses=0,
                        unique=True,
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


@bot.tree.command(
    name="say",
    description="Send a message to a selected text channel"
)
@app_commands.checks.has_permissions(administrator=True)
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
            "❌ This command can only be used inside a server.",
            ephemeral=True
        )
        return

    bot_member = interaction.guild.me
    if bot_member is None:
        await interaction.response.send_message(
            "❌ Could not verify the bot's permissions.",
            ephemeral=True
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
        await channel.send(
            message,
            allowed_mentions=discord.AllowedMentions.none()
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ Discord denied permission to send a message in that channel.",
            ephemeral=True
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            "❌ The message could not be sent. Please try again.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"✅ Message sent to {channel.mention}.",
        ephemeral=True
    )


@bot.tree.command(
    name="ticket-add",
    description="Add a member to this ticket"
)
@app_commands.describe(member="Member to add")
async def ticket_add(interaction, member: discord.Member):
    row = get_ticket(interaction.channel.id)

    if not row or not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message(
            "Staff only or ticket not found.",
            ephemeral=True
        )
        return

    await interaction.channel.set_permissions(
        member,
        view_channel=True,
        send_messages=True,
        read_message_history=True
    )

    await interaction.response.send_message(
        f"Added {member.mention}."
    )

@bot.tree.command(
    name="ticket-remove",
    description="Remove a member from this ticket"
)
@app_commands.describe(member="Member to remove")
async def ticket_remove(interaction, member: discord.Member):
    row = get_ticket(interaction.channel.id)

    if not row or not staff_check(interaction.guild, interaction.user):
        await interaction.response.send_message(
            "Staff only or ticket not found.",
            ephemeral=True
        )
        return

    if member.id == row[2]:
        await interaction.response.send_message(
            "You cannot remove the ticket owner.",
            ephemeral=True
        )
        return

    await interaction.channel.set_permissions(
        member,
        overwrite=None
    )

    await interaction.response.send_message(
        f"Removed {member.mention}."
    )

@bot.tree.command(
    name="transcript",
    description="Export this ticket's text transcript"
)
async def transcript(interaction):
    row = get_ticket(interaction.channel.id)

    if not row:
        await interaction.response.send_message(
            "This is not a ticket channel.",
            ephemeral=True
        )
        return

    if (
        interaction.user.id != row[2]
        and not staff_check(interaction.guild, interaction.user)
    ):
        await interaction.response.send_message(
            "You cannot export this ticket.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    lines = []

    async for message in interaction.channel.history(
        limit=None,
        oldest_first=True
    ):
        lines.append(
            f"[{message.created_at}] "
            f"{message.author} ({message.author.id}): {message.content}"
            + (f" | Attachments: {', '.join(a.url for a in message.attachments)}" if message.attachments else "")
        )

    content = "\n".join(lines) or "No messages in this ticket."

    file = discord.File(
        io.BytesIO(content.encode("utf-8")),
        filename=f"{interaction.channel.name}-transcript.txt"
    )

    await interaction.followup.send(
        "Transcript exported.",
        file=file,
        ephemeral=True
    )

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
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    set_server_language(interaction.guild.id, language.value)
    await interaction.response.send_message(
        tr(interaction.guild.id, "language_saved", language=LANGUAGES[language.value]),
        ephemeral=True
    )

# =====================================
# RESTORE VIEWS
# =====================================

async def restore_views():
    bot.add_view(TicketControls())

    con = database()
    cur = con.cursor()

    cur.execute(
        "SELECT guild_id, message_id FROM panels"
    )

    rows = cur.fetchall()
    con.close()

    for guild_id, message_id in rows:
        bot.add_view(
            TicketPanel(guild_id),
            message_id=message_id
        )


# =====================================
# SLASH COMMAND NAME LOCALIZATION
# Discord displays these names according to EACH USER'S Discord app language.
# This is separate from the server-wide /language setting.
# =====================================

def apply_command_localizations():
    locale_names = {
        "setup": {
            "chinese_cn": "设置", "malay": "tetapan", "german": "einstellungen",
            "hindi": "सेटअप", "portuguese_br": "configurar"
        },
        "panel": {
            "chinese_cn": "面板", "malay": "panel", "german": "panel",
            "hindi": "पैनल", "portuguese_br": "painel"
        },
        "say": {
            "chinese_cn": "说话", "malay": "hantar-mesej", "german": "sagen",
            "hindi": "कहें", "portuguese_br": "dizer"
        },
        "ticket-add": {
            "chinese_cn": "添加成员", "malay": "tambah-ahli", "german": "mitglied-hinzufuegen",
            "hindi": "सदस्य-जोड़ें", "portuguese_br": "adicionar-membro"
        },
        "ticket-remove": {
            "chinese_cn": "移除成员", "malay": "buang-ahli", "german": "mitglied-entfernen",
            "hindi": "सदस्य-हटाएं", "portuguese_br": "remover-membro"
        },
        "transcript": {
            "chinese_cn": "导出记录", "malay": "eksport-rekod", "german": "protokoll-exportieren",
            "hindi": "रिकॉर्ड-निर्यात", "portuguese_br": "exportar-registro"
        },
        "language": {
            "chinese_cn": "语言", "malay": "bahasa", "german": "sprache",
            "hindi": "भाषा", "portuguese_br": "idioma"
        },
        "developer-where": {
            "chinese_cn": "机器人服务器", "malay": "pelayan-bot", "german": "bot-server",
            "hindi": "बॉट-सर्वर", "portuguese_br": "servidores-bot"
        }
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
async def setup_hook():
    init_db()

    await restore_views()

    apply_command_localizations()
    await bot.tree.sync()

    print("Slash commands synced!")

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    print("Ticket System is online.")

if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True).start()
    bot.run(TOKEN)
