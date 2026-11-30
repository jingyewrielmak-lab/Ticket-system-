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
        ticket_limit INTEGER DEFAULT 1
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
        "ticket_limit": row[8] or 1
    }

    con.close()
    return result

def update_setting(guild_id, column, value):
    allowed = [
        "title", "description", "color",
        "categories", "staff_role",
        "log_channel", "parent_category",
        "ticket_limit"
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
    role_id = s["staff_role"]

    return (
        role_id != 0
        and any(role.id == role_id for role in member.roles)
    )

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

# =====================================
# SETUP DASHBOARD
# =====================================

class SetupDashboard(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(
        label="Edit Panel",
        style=discord.ButtonStyle.primary,
        emoji="⚙️"
    )
    async def edit_panel(self, interaction, button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "Administrator permission required.",
                ephemeral=True
            )
            return

        await interaction.response.send_modal(
            EditPanelModal(interaction.guild.id)
        )

    @discord.ui.button(
        label="Refresh",
        style=discord.ButtonStyle.secondary,
        emoji="🔄"
    )
    async def refresh(self, interaction, button):
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="Ticket System Dashboard",
                description=(
                    "⚙️ Edit Panel: Change your panel settings.\n\n"
                    "📢 Publish Panel: Use /panel.\n\n"
                    "🔧 Configuration: Use /ticket-config."
                ),
                color=discord.Color.blue()
            ),
            view=self
        )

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

        staff_role = guild.get_role(s["staff_role"])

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
        title="Ticket System Dashboard",
        description=(
            "Configure your ticket system below.\n\n"
            "⚙️ Edit Panel\n"
            "Change title, description, color and categories.\n\n"
            "📢 Publish Panel\n"
            "Use /panel to publish your ticket panel.\n\n"
            "🔧 Configuration\n"
            "Use /ticket-config to configure roles and channels."
        ),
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
            f"{message.author}: {message.content}"
        )

    content = "\n".join(lines)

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
# CONFIGURATION COMMAND
# =====================================

@bot.tree.command(
    name="ticket-config",
    description="Configure ticket system"
)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(
    staff_role="Staff role",
    log_channel="Log channel",
    parent_category="Ticket parent category",
    ticket_limit="Maximum open tickets"
)
async def ticket_config(
    interaction,
    staff_role: discord.Role = None,
    log_channel: discord.TextChannel = None,
    parent_category: discord.CategoryChannel = None,
    ticket_limit: app_commands.Range[int, 1, 10] = None
):
    gid = interaction.guild.id

    if staff_role is not None:
        update_setting(gid, "staff_role", staff_role.id)

    if log_channel is not None:
        update_setting(gid, "log_channel", log_channel.id)

    if parent_category is not None:
        update_setting(gid, "parent_category", parent_category.id)

    if ticket_limit is not None:
        update_setting(gid, "ticket_limit", ticket_limit)

    await interaction.response.send_message(
        "Ticket configuration updated.",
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
# STARTUP
# =====================================

@bot.event
async def setup_hook():
    init_db()

    await restore_views()

    await bot.tree.sync()

    print("Slash commands synced!")

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    print("Ticket System is online.")

if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True).start()
    bot.run(TOKEN)
