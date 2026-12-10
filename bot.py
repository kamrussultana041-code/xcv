import asyncio
from datetime import datetime, timezone
import json
import os
import random
import re
import time
from pathlib import Path

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = Path("giveaways.json")
TOKEN = os.getenv("DISCORD_TOKEN")
PORT = int(os.getenv("PORT", "8080"))

intents = discord.Intents.default()
intents.members = True


def load_giveaways() -> dict:
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_giveaways(data: dict) -> None:
    DATA_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def parse_duration(text: str) -> int | None:
    cleaned = text.strip().lower()
    if not re.fullmatch(r"(\d+[smhd])+", cleaned):
        return None
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    total = sum(int(val) * multipliers[unit] for val, unit in re.findall(r"(\d+)([smhd])", cleaned))
    return total if total >= 10 else None


def evaluate_member(member: discord.Member, gw: dict) -> tuple[bool, list[str], int]:
    """Checks all giveaway requirements. Returns: (is_worthy, failed_reasons, entry_weight)."""
    reasons: list[str] = []
    now = datetime.now(timezone.utc)
    role_ids = {r.id for r in member.roles}

    req_role = gw.get("required_role_id")
    if req_role and req_role not in role_ids:
        reasons.append(f"Missing required role <@&{req_role}>")

    blocked_role = gw.get("blocked_role_id")
    if blocked_role and blocked_role in role_ids:
        reasons.append(f"Has disqualified role <@&{blocked_role}>")

    min_acc = gw.get("min_account_days", 0)
    if min_acc > 0:
        acc_days = (now - member.created_at).days
        if acc_days < min_acc:
            reasons.append(f"Account age is {acc_days}d (needs {min_acc}d+)")

    min_srv = gw.get("min_server_days", 0)
    if min_srv > 0:
        srv_days = (now - member.joined_at).days if member.joined_at else 0
        if srv_days < min_srv:
            reasons.append(f"Time in server is {srv_days}d (needs {min_srv}d+)")

    min_msgs = gw.get("min_messages", 0)
    if min_msgs > 0:
        sent = gw.get("message_counts", {}).get(str(member.id), 0)
        if sent < min_msgs:
            reasons.append(f"Messages sent: {sent}/{min_msgs}")

    weight = 1
    bonus_role = gw.get("bonus_role_id")
    bonus_extra = gw.get("bonus_entries", 0)
    if bonus_role and bonus_extra > 0 and bonus_role in role_ids:
        weight += bonus_extra

    return (len(reasons) == 0), reasons, weight


def pick_weighted_winners(qualified_pool: dict[int, int], count: int) -> list[int]:
    pool = dict(qualified_pool)
    selected: list[int] = []
    for _ in range(min(count, len(pool))):
        user_ids = list(pool.keys())
        weights = list(pool.values())
        winner = random.choices(user_ids, weights=weights, k=1)[0]
        selected.append(winner)
        del pool[winner]
    return selected


def format_requirements(gw: dict) -> str:
    lines: list[str] = []
    if gw.get("required_role_id"):
        lines.append(f"• Required Role: <@&{gw['required_role_id']}>")
    if gw.get("blocked_role_id"):
        lines.append(f"• Excluded Role: <@&{gw['blocked_role_id']}>")
    if gw.get("min_messages", 0) > 0:
        lines.append(f"• Activity: Send **{gw['min_messages']}+** messages in this server")
    if gw.get("min_server_days", 0) > 0:
        lines.append(f"• Server Member: At least **{gw['min_server_days']} days**")
    if gw.get("min_account_days", 0) > 0:
        lines.append(f"• Account Age: At least **{gw['min_account_days']} days**")
    if gw.get("bonus_role_id") and gw.get("bonus_entries", 0) > 0:
        lines.append(f"• Bonus Chances: <@&{gw['bonus_role_id']}> gets **+{gw['bonus_entries']}** extra entries")
    return "\n".join(lines) if lines else "None (open to everyone)"


def build_giveaway_embed(
    gw: dict,
    winners_mentions: list[str] | None = None,
    qualified_count: int | None = None,
) -> discord.Embed:
    ended = gw["ended"]
    embed = discord.Embed(
        title=f"🎉 {gw['prize']}",
        color=discord.Color.gold() if ended else discord.Color.blurple(),
    )

    if ended:
        winner_text = ", ".join(winners_mentions) if winners_mentions else "No qualified winners."
        embed.description = (
            f"**Ended:** <t:{gw['end_time']}:R> (<t:{gw['end_time']}:f>)\n"
            f"**Hosted by:** <@{gw['host_id']}>\n"
            f"**Winner(s):** {winner_text}"
        )
    else:
        embed.description = (
            f"Click **Enter Giveaway** below to join!\n\n"
            f"**Ends:** <t:{gw['end_time']}:R> (<t:{gw['end_time']}:f>)\n"
            f"**Hosted by:** <@{gw['host_id']}>\n"
            f"**Winners:** {gw['winners']}"
        )

    embed.add_field(name="Requirements", value=format_requirements(gw), inline=False)
    embed.add_field(name="Total Entries", value=str(len(gw["entries"])), inline=True)
    if ended and qualified_count is not None:
        embed.add_field(name="Qualified Entrants", value=str(qualified_count), inline=True)

    embed.set_footer(text="Giveaway Ended" if ended else "Requirements are re-checked when the giveaway ends")
    return embed


class GiveawayView(discord.ui.View):
    def __init__(self, disabled: bool = False):
        super().__init__(timeout=None)
        if disabled:
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
                    if item.custom_id == "giveaway:toggle_entry":
                        item.label = "Giveaway Ended"
                        item.style = discord.ButtonStyle.secondary

    @discord.ui.button(label="🎉 Enter Giveaway", style=discord.ButtonStyle.primary, custom_id="giveaway:toggle_entry")
    async def toggle_entry(self, interaction: discord.Interaction, button: discord.ui.Button):
        msg_id = str(interaction.message.id)
        gw = bot.giveaways.get(msg_id)

        if not gw:
            await interaction.response.send_message("This giveaway is no longer tracked.", ephemeral=True)
            return
        if gw["ended"]:
            await interaction.response.send_message("This giveaway has already ended.", ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member):
            return

        user_id = interaction.user.id
        if user_id in gw["entries"]:
            gw["entries"].remove(user_id)
            save_giveaways(bot.giveaways)
            await interaction.message.edit(embed=build_giveaway_embed(gw), view=GiveawayView())
            await interaction.response.send_message("You have **left** the giveaway.", ephemeral=True)
            return

        is_worthy, reasons, weight = evaluate_member(interaction.user, gw)
        non_message_reasons = [r for r in reasons if not r.startswith("Messages sent:")]

        if non_message_reasons:
            failed_text = "\n".join(f"❌ {r}" for r in non_message_reasons)
            await interaction.response.send_message(
                f"You do not meet the requirements to enter:\n{failed_text}",
                ephemeral=True,
            )
            return

        gw["entries"].append(user_id)
        save_giveaways(bot.giveaways)
        await interaction.message.edit(embed=build_giveaway_embed(gw), view=GiveawayView())

        if not is_worthy:
            msg_note = "\n".join(f"⚠️ {r}" for r in reasons)
            await interaction.response.send_message(
                f"You entered with **{weight}x** chance, but you must finish this before the giveaway ends to win:\n{msg_note}",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"✅ You entered and meet all requirements (**{weight}x** entry chance)!",
                ephemeral=True,
            )

    @discord.ui.button(label="📋 Check Eligibility", style=discord.ButtonStyle.secondary, custom_id="giveaway:check_status")
    async def check_status(self, interaction: discord.Interaction, button: discord.ui.Button):
        gw = bot.giveaways.get(str(interaction.message.id))
        if not gw or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Giveaway data not found.", ephemeral=True)
            return

        is_worthy, reasons, weight = evaluate_member(interaction.user, gw)
        entered = interaction.user.id in gw["entries"]

        if is_worthy:
            status = (
                f"✅ **Qualified to win!**\n"
                f"• Entered: **{'Yes' if entered else 'No (click Enter Giveaway)'}**\n"
                f"• Entry Weight: **{weight}x**"
            )
        else:
            missing = "\n".join(f"❌ {r}" for r in reasons)
            status = f"⚠️ **Not yet qualified:**\n{missing}\n• Entered: **{'Yes' if entered else 'No'}**"

        await interaction.response.send_message(status, ephemeral=True)


class GiveawayBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.giveaways: dict = load_giveaways()
        self.dirty: bool = False
        self.web_runner: web.AppRunner | None = None
        self.http_session: aiohttp.ClientSession | None = None

        # Unclaimed Roblox Group Finder state
        self.scanner_task: asyncio.Task | None = None
        self.scanner_stats: dict = {
            "running": False,
            "channel_id": None,
            "min_robux": 100,
            "min_id": 1_000_000,
            "max_id": 17_000_000,
            "scanned": 0,
            "unclaimed_active": 0,
            "hits": 0,
            "rate_limits": 0,
            "found_ids": set(),
        }

    async def start_webserver(self):
        app = web.Application()

        async def health_check(request: web.Request) -> web.Response:
            return web.Response(text="Giveaway Bot is online!")

        app.router.add_get("/", health_check)
        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()
        site = web.TCPSite(self.web_runner, "0.0.0.0", PORT)
        await site.start()
        print(f"[Web] Health server running on port {PORT}")

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12),
            headers={"User-Agent": "FortRedfieldBot/1.0"},
        )
        self.add_view(GiveawayView())
        await self.start_webserver()
        self.check_giveaways.start()
        await self.tree.sync()
        print("[Bot] Slash commands synced globally.")

    async def close(self):
        if self.scanner_task and not self.scanner_task.done():
            self.scanner_task.cancel()
        if self.dirty:
            save_giveaways(self.giveaways)
        if self.http_session:
            await self.http_session.close()
        if self.web_runner:
            await self.web_runner.cleanup()
        await super().close()

    # ---------- Roblox Group Verification Helpers ----------

    async def inspect_roblox_group(self, group_id: int) -> tuple[dict | None, bool]:
        """
        Inspects a single Roblox group via v1 API + public currency API.
        Returns: (group_report_dict_or_None, was_rate_limited)
        """
        if not self.http_session:
            return None, False

        v1_url = f"https://groups.roblox.com/v1/groups/{group_id}"
        try:
            async with self.http_session.get(v1_url) as resp:
                if resp.status == 429:
                    return None, True
                if resp.status != 200:
                    return None, False
                info = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None, False

        if "errors" in info or not info.get("id"):
            return None, False

        is_locked = bool(info.get("isLocked", False))
        owner = info.get("owner")
        public_entry = bool(info.get("publicEntryAllowed", False))

        # Fetch public group funds (returns None if funds are private / 403)
        robux: int | None = None
        funds_url = f"https://economy.roblox.com/v1/groups/{group_id}/currency"
        try:
            async with self.http_session.get(funds_url) as f_resp:
                if f_resp.status == 429:
                    return None, True
                if f_resp.status == 200:
                    f_data = await f_resp.json()
                    if isinstance(f_data.get("robux"), int):
                        robux = f_data["robux"]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass

        return {
            "id": info["id"],
            "name": info.get("name", "Unknown Group"),
            "members": info.get("memberCount", 0),
            "owner": owner,
            "is_locked": is_locked,
            "public_entry": public_entry,
            "robux": robux,
            "url": f"https://www.roblox.com/groups/{info['id']}",
        }, False

    async def run_group_scanner(self, channel_id: int, min_robux: int, min_id: int, max_id: int):
        """Background scanner that batch-checks Roblox groups and posts unclaimed active groups with 100+ Robux."""
        stats = self.scanner_stats
        stats.update(
            {
                "running": True,
                "channel_id": channel_id,
                "min_robux": min_robux,
                "min_id": min_id,
                "max_id": max_id,
                "scanned": 0,
                "unclaimed_active": 0,
                "hits": 0,
                "rate_limits": 0,
                "found_ids": set(),
            }
        )

        backoff = 3.0
        try:
            while stats["running"]:
                batch_ids = [random.randint(min_id, max_id) for _ in range(50)]
                ids_param = ",".join(str(gid) for gid in batch_ids)
                v2_url = f"https://groups.roblox.com/v2/groups?groupIds={ids_param}"

                try:
                    async with self.http_session.get(v2_url) as resp:
                        if resp.status == 429:
                            stats["rate_limits"] += 1
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 1.5, 45.0)
                            continue
                        if resp.status != 200:
                            await asyncio.sleep(2.0)
                            continue
                        payload = await resp.json()
                        backoff = 3.0
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    await asyncio.sleep(3.0)
                    continue

                groups = payload.get("data", [])
                stats["scanned"] += len(batch_ids)

                # Candidate pre-filter: owner is None (unclaimed)
                candidates = [
                    g["id"]
                    for g in groups
                    if g.get("owner") is None and g.get("id") not in stats["found_ids"]
                ]

                for gid in candidates:
                    if not stats["running"]:
                        break

                    report, rate_limited = await self.inspect_roblox_group(gid)
                    if rate_limited:
                        stats["rate_limits"] += 1
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 1.5, 45.0)
                        continue

                    if not report:
                        continue

                    # Strictly exclude deactivated (isLocked), owned, or closed groups
                    if report["is_locked"] or report["owner"] is not None or not report["public_entry"]:
                        continue

                    stats["unclaimed_active"] += 1

                    # Must have public Robux >= min_robux
                    if report["robux"] is not None and report["robux"] >= min_robux:
                        stats["found_ids"].add(gid)
                        stats["hits"] += 1

                        channel = self.get_channel(channel_id)
                        if channel is None:
                            try:
                                channel = await self.fetch_channel(channel_id)
                            except discord.HTTPException:
                                channel = None

                        if isinstance(channel, discord.TextChannel):
                            embed = discord.Embed(
                                title=f"💰 Unclaimed Group Found: {report['name']}",
                                url=report["url"],
                                color=discord.Color.green(),
                                description=(
                                    f"**Group ID:** `{report['id']}`\n"
                                    f"**Public Group Funds:** **{report['robux']:,} Robux**\n"
                                    f"**Members:** `{report['members']:,}`\n"
                                    f"**Status:** ✅ Active (Not Locked) • Open to Join & Claim"
                                ),
                            )
                            embed.set_footer(text="Claim this group first before hosting a giveaway for it!")
                            try:
                                await channel.send(embed=embed)
                            except discord.HTTPException:
                                pass

                    await asyncio.sleep(0.35)

                await asyncio.sleep(1.2)
        except asyncio.CancelledError:
            pass
        finally:
            stats["running"] = False

    # ---------- Giveaway Helpers ----------

    async def get_qualified_pool(
        self, guild: discord.Guild, gw: dict, exclude_ids: set[int] | None = None
    ) -> tuple[dict[int, int], int]:
        exclude = exclude_ids or set()
        qualified: dict[int, int] = {}
        disqualified = 0

        for uid in gw["entries"]:
            if uid in exclude:
                continue
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except discord.HTTPException:
                    disqualified += 1
                    continue

            is_worthy, _, weight = evaluate_member(member, gw)
            if is_worthy:
                qualified[uid] = weight
            else:
                disqualified += 1

        return qualified, disqualified

    async def finish_giveaway(self, msg_id: str) -> str:
        gw = self.giveaways.get(msg_id)
        if not gw or gw["ended"]:
            return "Giveaway not found or already ended."

        gw["ended"] = True
        gw["end_time"] = min(gw["end_time"], int(time.time()))

        guild = self.get_guild(gw["guild_id"])
        if guild is None:
            try:
                guild = await self.fetch_guild(gw["guild_id"])
            except discord.HTTPException:
                save_giveaways(self.giveaways)
                return "Could not fetch server."

        qualified_pool, disqualified = await self.get_qualified_pool(guild, gw)
        chosen_ids = pick_weighted_winners(qualified_pool, gw["winners"])
        gw["winner_ids"] = chosen_ids
        save_giveaways(self.giveaways)

        winners_mentions = [f"<@{uid}>" for uid in chosen_ids]
        channel = self.get_channel(gw["channel_id"])
        if channel is None:
            try:
                channel = await self.fetch_channel(gw["channel_id"])
            except discord.HTTPException:
                return "Could not access giveaway channel."

        if isinstance(channel, discord.TextChannel):
            try:
                msg = await channel.fetch_message(int(msg_id))
                await msg.edit(
                    embed=build_giveaway_embed(gw, winners_mentions, qualified_count=len(qualified_pool)),
                    view=GiveawayView(disabled=True),
                )
                if winners_mentions:
                    await msg.reply(
                        f"🎉 Congratulations {', '.join(winners_mentions)}! You won **{gw['prize']}**!\n"
                        f"*(Verified from **{len(qualified_pool)}** qualified entrants; **{disqualified}** did not meet requirements.)*"
                    )
                else:
                    await msg.reply(
                        f"The giveaway for **{gw['prize']}** ended with **0** qualified winners "
                        f"({disqualified} entrant(s) failed the requirements)."
                    )
            except discord.HTTPException:
                pass

        return f"Ended **{gw['prize']}** ({len(qualified_pool)} qualified, {disqualified} disqualified)."

    @tasks.loop(seconds=10)
    async def check_giveaways(self):
        if self.dirty:
            save_giveaways(self.giveaways)
            self.dirty = False

        now = int(time.time())
        expired = [mid for mid, gw in list(self.giveaways.items()) if not gw["ended"] and gw["end_time"] <= now]
        for mid in expired:
            await self.finish_giveaway(mid)

    @check_giveaways.before_loop
    async def before_check_giveaways(self):
        await self.wait_until_ready()


bot = GiveawayBot()


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    guild_id = message.guild.id
    uid_str = str(message.author.id)
    for gw in bot.giveaways.values():
        if not gw["ended"] and gw["guild_id"] == guild_id and gw.get("min_messages", 0) > 0:
            counts = gw.setdefault("message_counts", {})
            counts[uid_str] = counts.get(uid_str, 0) + 1
            bot.dirty = True

    await bot.process_commands(message)


# ================= GIVEAWAY COMMANDS =================

@bot.tree.command(name="gstart", description="Start a giveaway with automatic requirement verification.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    prize="What you are giving away",
    duration="Length (e.g. 30s, 10m, 2h, 1d, 1d12h)",
    winners="Number of winners (default: 1)",
    required_role="Role required to win",
    min_messages="Messages a user must send in the server before it ends",
    min_server_days="Minimum days the user must have been in this server",
    min_account_days="Minimum Discord account age in days (blocks alts)",
    bonus_role="Role that gets extra entry chances",
    bonus_entries="How many extra entries the bonus role gets (default: 2)",
    blocked_role="Role that is disqualified from entering/winning",
)
async def gstart(
    interaction: discord.Interaction,
    prize: str,
    duration: str,
    winners: app_commands.Range[int, 1, 20] = 1,
    required_role: discord.Role | None = None,
    min_messages: app_commands.Range[int, 0, 5000] = 0,
    min_server_days: app_commands.Range[int, 0, 3650] = 0,
    min_account_days: app_commands.Range[int, 0, 3650] = 0,
    bonus_role: discord.Role | None = None,
    bonus_entries: app_commands.Range[int, 1, 20] = 2,
    blocked_role: discord.Role | None = None,
):
    seconds = parse_duration(duration)
    if seconds is None:
        await interaction.response.send_message(
            "Invalid duration. Use formats like `30s`, `10m`, `2h`, `1d`, or `1d12h` (minimum 10s).",
            ephemeral=True,
        )
        return

    gw = {
        "channel_id": interaction.channel_id,
        "guild_id": interaction.guild_id,
        "prize": prize,
        "winners": winners,
        "host_id": interaction.user.id,
        "end_time": int(time.time()) + seconds,
        "required_role_id": required_role.id if required_role else None,
        "blocked_role_id": blocked_role.id if blocked_role else None,
        "min_messages": min_messages,
        "min_server_days": min_server_days,
        "min_account_days": min_account_days,
        "bonus_role_id": bonus_role.id if bonus_role else None,
        "bonus_entries": bonus_entries if bonus_role else 0,
        "message_counts": {},
        "entries": [],
        "winner_ids": [],
        "ended": False,
    }

    await interaction.response.send_message("Giveaway created with requirement checks active!", ephemeral=True)
    msg = await interaction.channel.send(embed=build_giveaway_embed(gw), view=GiveawayView())
    bot.giveaways[str(msg.id)] = gw
    save_giveaways(bot.giveaways)


@bot.tree.command(name="gend", description="End an active giveaway early and verify worthy winners.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(message_id="The Message ID of the giveaway")
async def gend(interaction: discord.Interaction, message_id: str):
    await interaction.response.defer(ephemeral=True)
    result = await bot.finish_giveaway(message_id.strip())
    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(name="greroll", description="Pick a new qualified winner for an ended giveaway.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(message_id="The Message ID of the ended giveaway")
async def greroll(interaction: discord.Interaction, message_id: str):
    await interaction.response.defer()
    gw = bot.giveaways.get(message_id.strip())
    if not gw:
        await interaction.followup.send("Giveaway not found.", ephemeral=True)
        return
    if not gw["ended"]:
        await interaction.followup.send("That giveaway hasn't ended yet. Use `/gend` first.", ephemeral=True)
        return
    if not interaction.guild:
        return

    previous_winners = set(gw.get("winner_ids", []))
    qualified_pool, _ = await bot.get_qualified_pool(interaction.guild, gw, exclude_ids=previous_winners)
    if not qualified_pool:
        await interaction.followup.send("No remaining qualified entrants left to reroll.")
        return

    new_winner = pick_weighted_winners(qualified_pool, 1)[0]
    gw.setdefault("winner_ids", []).append(new_winner)
    save_giveaways(bot.giveaways)

    await interaction.followup.send(f"🎉 New verified winner for **{gw['prize']}**: <@{new_winner}>!")


# ================= ROBLOX UNCLAIMED GROUP FINDER COMMANDS =================

@bot.tree.command(name="gfind_start", description="Scan for active, unclaimed Roblox groups with public Robux funds.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    min_robux="Minimum public Robux funds required (default: 100)",
    channel="Channel to post verified hits (defaults to current channel — use a private staff channel)",
    min_id="Lowest Roblox Group ID to scan (default: 1000000)",
    max_id="Highest Roblox Group ID to scan (default: 17000000)",
)
async def gfind_start(
    interaction: discord.Interaction,
    min_robux: app_commands.Range[int, 0, 1_000_000] = 100,
    channel: discord.TextChannel | None = None,
    min_id: app_commands.Range[int, 1, 50_000_000] = 1_000_000,
    max_id: app_commands.Range[int, 1, 50_000_000] = 17_000_000,
):
    if bot.scanner_task and not bot.scanner_task.done():
        await interaction.response.send_message(
            "A group scan is already running. Use `/gfind_status` to check progress or `/gfind_stop` to stop it.",
            ephemeral=True,
        )
        return
    if min_id >= max_id:
        await interaction.response.send_message("`min_id` must be smaller than `max_id`.", ephemeral=True)
        return

    target_channel = channel or interaction.channel
    bot.scanner_task = asyncio.create_task(
        bot.run_group_scanner(target_channel.id, min_robux, min_id, max_id)
    )
    await interaction.response.send_message(
        f"✅ Started scanning Roblox groups (`{min_id:,}` – `{max_id:,}`).\n"
        f"• **Filter:** Unclaimed (`owner = None`), Active (`isLocked = False`), Open (`publicEntryAllowed = True`), **≥ {min_robux:,} public Robux**\n"
        f"• **Alert Channel:** {target_channel.mention}",
        ephemeral=True,
    )


@bot.tree.command(name="gfind_stop", description="Stop the running Roblox unclaimed group scanner.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def gfind_stop(interaction: discord.Interaction):
    if not bot.scanner_task or bot.scanner_task.done():
        await interaction.response.send_message("No group scanner is currently running.", ephemeral=True)
        return

    bot.scanner_stats["running"] = False
    bot.scanner_task.cancel()
    await interaction.response.send_message(
        f"🛑 Group scanner stopped. Total checked: **{bot.scanner_stats['scanned']:,}** | Hits: **{bot.scanner_stats['hits']}**.",
        ephemeral=True,
    )


@bot.tree.command(name="gfind_status", description="Check live stats of the Roblox unclaimed group scanner.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def gfind_status(interaction: discord.Interaction):
    s = bot.scanner_stats
    state = "🟢 Running" if s["running"] else "🔴 Stopped"
    await interaction.response.send_message(
        f"**Roblox Group Scanner — {state}**\n"
        f"• **IDs Scanned:** `{s['scanned']:,}`\n"
        f"• **Active Unclaimed Found:** `{s['unclaimed_active']:,}`\n"
        f"• **Hits (≥ {s['min_robux']:,} R$):** `{s['hits']}`\n"
        f"• **Rate-Limit Pauses:** `{s['rate_limits']}`",
        ephemeral=True,
    )


@bot.tree.command(name="gcheck", description="Verify a single Roblox Group ID (active, unclaimed, and public Robux).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(group_id="The Roblox Group ID to inspect")
async def gcheck(interaction: discord.Interaction, group_id: app_commands.Range[int, 1, 999_999_999]):
    await interaction.response.defer(ephemeral=True)
    report, rate_limited = await bot.inspect_roblox_group(group_id)

    if rate_limited:
        await interaction.followup.send("⚠️ Roblox API rate-limited this request. Try again in a few seconds.", ephemeral=True)
        return
    if not report:
        await interaction.followup.send(f"❌ Group `{group_id}` does not exist or could not be fetched.", ephemeral=True)
        return

    status_locked = "❌ Deactivated / Locked" if report["is_locked"] else "✅ Active"
    status_owner = "✅ Unclaimed" if report["owner"] is None else f"❌ Owned by `{report['owner'].get('username', 'Unknown')}`"
    status_entry = "✅ Open to Join" if report["public_entry"] else "❌ Closed / Approval Required"
    funds_text = f"**{report['robux']:,} Robux**" if report["robux"] is not None else "🔒 Private / Hidden"

    claimable = (not report["is_locked"]) and (report["owner"] is None) and report["public_entry"]
    embed = discord.Embed(
        title=f"{report['name']} (`{report['id']}`)",
        url=report["url"],
        color=discord.Color.green() if claimable else discord.Color.orange(),
        description=(
            f"**Group Status:** {status_locked}\n"
            f"**Ownership:** {status_owner}\n"
            f"**Entry:** {status_entry}\n"
            f"**Public Funds:** {funds_text}\n"
            f"**Members:** `{report['members']:,}`"
        ),
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    msg = f"Error: {error}"
    if isinstance(error, app_commands.MissingPermissions):
        msg = "You need the **Manage Server** permission to run this command."
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


@bot.event
async def on_ready():
    print(f"[Bot] Logged in as {bot.user} (ID: {bot.user.id})")


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable.")
    bot.run(TOKEN)import asyncio
from datetime import datetime, timezone
import json
import os
import random
import re
import time
from pathlib import Path

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = Path("giveaways.json")
TOKEN = os.getenv("DISCORD_TOKEN")
PORT = int(os.getenv("PORT", "8080"))

intents = discord.Intents.default()
intents.members = True


def load_giveaways() -> dict:
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_giveaways(data: dict) -> None:
    DATA_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def parse_duration(text: str) -> int | None:
    cleaned = text.strip().lower()
    if not re.fullmatch(r"(\d+[smhd])+", cleaned):
        return None
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    total = sum(int(val) * multipliers[unit] for val, unit in re.findall(r"(\d+)([smhd])", cleaned))
    return total if total >= 10 else None


def evaluate_member(member: discord.Member, gw: dict) -> tuple[bool, list[str], int]:
    """Checks all giveaway requirements. Returns: (is_worthy, failed_reasons, entry_weight)."""
    reasons: list[str] = []
    now = datetime.now(timezone.utc)
    role_ids = {r.id for r in member.roles}

    req_role = gw.get("required_role_id")
    if req_role and req_role not in role_ids:
        reasons.append(f"Missing required role <@&{req_role}>")

    blocked_role = gw.get("blocked_role_id")
    if blocked_role and blocked_role in role_ids:
        reasons.append(f"Has disqualified role <@&{blocked_role}>")

    min_acc = gw.get("min_account_days", 0)
    if min_acc > 0:
        acc_days = (now - member.created_at).days
        if acc_days < min_acc:
            reasons.append(f"Account age is {acc_days}d (needs {min_acc}d+)")

    min_srv = gw.get("min_server_days", 0)
    if min_srv > 0:
        srv_days = (now - member.joined_at).days if member.joined_at else 0
        if srv_days < min_srv:
            reasons.append(f"Time in server is {srv_days}d (needs {min_srv}d+)")

    min_msgs = gw.get("min_messages", 0)
    if min_msgs > 0:
        sent = gw.get("message_counts", {}).get(str(member.id), 0)
        if sent < min_msgs:
            reasons.append(f"Messages sent: {sent}/{min_msgs}")

    weight = 1
    bonus_role = gw.get("bonus_role_id")
    bonus_extra = gw.get("bonus_entries", 0)
    if bonus_role and bonus_extra > 0 and bonus_role in role_ids:
        weight += bonus_extra

    return (len(reasons) == 0), reasons, weight


def pick_weighted_winners(qualified_pool: dict[int, int], count: int) -> list[int]:
    pool = dict(qualified_pool)
    selected: list[int] = []
    for _ in range(min(count, len(pool))):
        user_ids = list(pool.keys())
        weights = list(pool.values())
        winner = random.choices(user_ids, weights=weights, k=1)[0]
        selected.append(winner)
        del pool[winner]
    return selected


def format_requirements(gw: dict) -> str:
    lines: list[str] = []
    if gw.get("required_role_id"):
        lines.append(f"• Required Role: <@&{gw['required_role_id']}>")
    if gw.get("blocked_role_id"):
        lines.append(f"• Excluded Role: <@&{gw['blocked_role_id']}>")
    if gw.get("min_messages", 0) > 0:
        lines.append(f"• Activity: Send **{gw['min_messages']}+** messages in this server")
    if gw.get("min_server_days", 0) > 0:
        lines.append(f"• Server Member: At least **{gw['min_server_days']} days**")
    if gw.get("min_account_days", 0) > 0:
        lines.append(f"• Account Age: At least **{gw['min_account_days']} days**")
    if gw.get("bonus_role_id") and gw.get("bonus_entries", 0) > 0:
        lines.append(f"• Bonus Chances: <@&{gw['bonus_role_id']}> gets **+{gw['bonus_entries']}** extra entries")
    return "\n".join(lines) if lines else "None (open to everyone)"


def build_giveaway_embed(
    gw: dict,
    winners_mentions: list[str] | None = None,
    qualified_count: int | None = None,
) -> discord.Embed:
    ended = gw["ended"]
    embed = discord.Embed(
        title=f"🎉 {gw['prize']}",
        color=discord.Color.gold() if ended else discord.Color.blurple(),
    )

    if ended:
        winner_text = ", ".join(winners_mentions) if winners_mentions else "No qualified winners."
        embed.description = (
            f"**Ended:** <t:{gw['end_time']}:R> (<t:{gw['end_time']}:f>)\n"
            f"**Hosted by:** <@{gw['host_id']}>\n"
            f"**Winner(s):** {winner_text}"
        )
    else:
        embed.description = (
            f"Click **Enter Giveaway** below to join!\n\n"
            f"**Ends:** <t:{gw['end_time']}:R> (<t:{gw['end_time']}:f>)\n"
            f"**Hosted by:** <@{gw['host_id']}>\n"
            f"**Winners:** {gw['winners']}"
        )

    embed.add_field(name="Requirements", value=format_requirements(gw), inline=False)
    embed.add_field(name="Total Entries", value=str(len(gw["entries"])), inline=True)
    if ended and qualified_count is not None:
        embed.add_field(name="Qualified Entrants", value=str(qualified_count), inline=True)

    embed.set_footer(text="Giveaway Ended" if ended else "Requirements are re-checked when the giveaway ends")
    return embed


class GiveawayView(discord.ui.View):
    def __init__(self, disabled: bool = False):
        super().__init__(timeout=None)
        if disabled:
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
                    if item.custom_id == "giveaway:toggle_entry":
                        item.label = "Giveaway Ended"
                        item.style = discord.ButtonStyle.secondary

    @discord.ui.button(label="🎉 Enter Giveaway", style=discord.ButtonStyle.primary, custom_id="giveaway:toggle_entry")
    async def toggle_entry(self, interaction: discord.Interaction, button: discord.ui.Button):
        msg_id = str(interaction.message.id)
        gw = bot.giveaways.get(msg_id)

        if not gw:
            await interaction.response.send_message("This giveaway is no longer tracked.", ephemeral=True)
            return
        if gw["ended"]:
            await interaction.response.send_message("This giveaway has already ended.", ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member):
            return

        user_id = interaction.user.id
        if user_id in gw["entries"]:
            gw["entries"].remove(user_id)
            save_giveaways(bot.giveaways)
            await interaction.message.edit(embed=build_giveaway_embed(gw), view=GiveawayView())
            await interaction.response.send_message("You have **left** the giveaway.", ephemeral=True)
            return

        is_worthy, reasons, weight = evaluate_member(interaction.user, gw)
        non_message_reasons = [r for r in reasons if not r.startswith("Messages sent:")]

        if non_message_reasons:
            failed_text = "\n".join(f"❌ {r}" for r in non_message_reasons)
            await interaction.response.send_message(
                f"You do not meet the requirements to enter:\n{failed_text}",
                ephemeral=True,
            )
            return

        gw["entries"].append(user_id)
        save_giveaways(bot.giveaways)
        await interaction.message.edit(embed=build_giveaway_embed(gw), view=GiveawayView())

        if not is_worthy:
            msg_note = "\n".join(f"⚠️ {r}" for r in reasons)
            await interaction.response.send_message(
                f"You entered with **{weight}x** chance, but you must finish this before the giveaway ends to win:\n{msg_note}",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"✅ You entered and meet all requirements (**{weight}x** entry chance)!",
                ephemeral=True,
            )

    @discord.ui.button(label="📋 Check Eligibility", style=discord.ButtonStyle.secondary, custom_id="giveaway:check_status")
    async def check_status(self, interaction: discord.Interaction, button: discord.ui.Button):
        gw = bot.giveaways.get(str(interaction.message.id))
        if not gw or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Giveaway data not found.", ephemeral=True)
            return

        is_worthy, reasons, weight = evaluate_member(interaction.user, gw)
        entered = interaction.user.id in gw["entries"]

        if is_worthy:
            status = (
                f"✅ **Qualified to win!**\n"
                f"• Entered: **{'Yes' if entered else 'No (click Enter Giveaway)'}**\n"
                f"• Entry Weight: **{weight}x**"
            )
        else:
            missing = "\n".join(f"❌ {r}" for r in reasons)
            status = f"⚠️ **Not yet qualified:**\n{missing}\n• Entered: **{'Yes' if entered else 'No'}**"

        await interaction.response.send_message(status, ephemeral=True)


class GiveawayBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.giveaways: dict = load_giveaways()
        self.dirty: bool = False
        self.web_runner: web.AppRunner | None = None
        self.http_session: aiohttp.ClientSession | None = None

        # Unclaimed Roblox Group Finder state
        self.scanner_task: asyncio.Task | None = None
        self.scanner_stats: dict = {
            "running": False,
            "channel_id": None,
            "min_robux": 100,
            "min_id": 1_000_000,
            "max_id": 17_000_000,
            "scanned": 0,
            "unclaimed_active": 0,
            "hits": 0,
            "rate_limits": 0,
            "found_ids": set(),
        }

    async def start_webserver(self):
        app = web.Application()

        async def health_check(request: web.Request) -> web.Response:
            return web.Response(text="Giveaway Bot is online!")

        app.router.add_get("/", health_check)
        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()
        site = web.TCPSite(self.web_runner, "0.0.0.0", PORT)
        await site.start()
        print(f"[Web] Health server running on port {PORT}")

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12),
            headers={"User-Agent": "FortRedfieldBot/1.0"},
        )
        self.add_view(GiveawayView())
        await self.start_webserver()
        self.check_giveaways.start()
        await self.tree.sync()
        print("[Bot] Slash commands synced globally.")

    async def close(self):
        if self.scanner_task and not self.scanner_task.done():
            self.scanner_task.cancel()
        if self.dirty:
            save_giveaways(self.giveaways)
        if self.http_session:
            await self.http_session.close()
        if self.web_runner:
            await self.web_runner.cleanup()
        await super().close()

    # ---------- Roblox Group Verification Helpers ----------

    async def inspect_roblox_group(self, group_id: int) -> tuple[dict | None, bool]:
        """
        Inspects a single Roblox group via v1 API + public currency API.
        Returns: (group_report_dict_or_None, was_rate_limited)
        """
        if not self.http_session:
            return None, False

        v1_url = f"https://groups.roblox.com/v1/groups/{group_id}"
        try:
            async with self.http_session.get(v1_url) as resp:
                if resp.status == 429:
                    return None, True
                if resp.status != 200:
                    return None, False
                info = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None, False

        if "errors" in info or not info.get("id"):
            return None, False

        is_locked = bool(info.get("isLocked", False))
        owner = info.get("owner")
        public_entry = bool(info.get("publicEntryAllowed", False))

        # Fetch public group funds (returns None if funds are private / 403)
        robux: int | None = None
        funds_url = f"https://economy.roblox.com/v1/groups/{group_id}/currency"
        try:
            async with self.http_session.get(funds_url) as f_resp:
                if f_resp.status == 429:
                    return None, True
                if f_resp.status == 200:
                    f_data = await f_resp.json()
                    if isinstance(f_data.get("robux"), int):
                        robux = f_data["robux"]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass

        return {
            "id": info["id"],
            "name": info.get("name", "Unknown Group"),
            "members": info.get("memberCount", 0),
            "owner": owner,
            "is_locked": is_locked,
            "public_entry": public_entry,
            "robux": robux,
            "url": f"https://www.roblox.com/groups/{info['id']}",
        }, False

    async def run_group_scanner(self, channel_id: int, min_robux: int, min_id: int, max_id: int):
        """Background scanner that batch-checks Roblox groups and posts unclaimed active groups with 100+ Robux."""
        stats = self.scanner_stats
        stats.update(
            {
                "running": True,
                "channel_id": channel_id,
                "min_robux": min_robux,
                "min_id": min_id,
                "max_id": max_id,
                "scanned": 0,
                "unclaimed_active": 0,
                "hits": 0,
                "rate_limits": 0,
                "found_ids": set(),
            }
        )

        backoff = 3.0
        try:
            while stats["running"]:
                batch_ids = [random.randint(min_id, max_id) for _ in range(50)]
                ids_param = ",".join(str(gid) for gid in batch_ids)
                v2_url = f"https://groups.roblox.com/v2/groups?groupIds={ids_param}"

                try:
                    async with self.http_session.get(v2_url) as resp:
                        if resp.status == 429:
                            stats["rate_limits"] += 1
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 1.5, 45.0)
                            continue
                        if resp.status != 200:
                            await asyncio.sleep(2.0)
                            continue
                        payload = await resp.json()
                        backoff = 3.0
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    await asyncio.sleep(3.0)
                    continue

                groups = payload.get("data", [])
                stats["scanned"] += len(batch_ids)

                # Candidate pre-filter: owner is None (unclaimed)
                candidates = [
                    g["id"]
                    for g in groups
                    if g.get("owner") is None and g.get("id") not in stats["found_ids"]
                ]

                for gid in candidates:
                    if not stats["running"]:
                        break

                    report, rate_limited = await self.inspect_roblox_group(gid)
                    if rate_limited:
                        stats["rate_limits"] += 1
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 1.5, 45.0)
                        continue

                    if not report:
                        continue

                    # Strictly exclude deactivated (isLocked), owned, or closed groups
                    if report["is_locked"] or report["owner"] is not None or not report["public_entry"]:
                        continue

                    stats["unclaimed_active"] += 1

                    # Must have public Robux >= min_robux
                    if report["robux"] is not None and report["robux"] >= min_robux:
                        stats["found_ids"].add(gid)
                        stats["hits"] += 1

                        channel = self.get_channel(channel_id)
                        if channel is None:
                            try:
                                channel = await self.fetch_channel(channel_id)
                            except discord.HTTPException:
                                channel = None

                        if isinstance(channel, discord.TextChannel):
                            embed = discord.Embed(
                                title=f"💰 Unclaimed Group Found: {report['name']}",
                                url=report["url"],
                                color=discord.Color.green(),
                                description=(
                                    f"**Group ID:** `{report['id']}`\n"
                                    f"**Public Group Funds:** **{report['robux']:,} Robux**\n"
                                    f"**Members:** `{report['members']:,}`\n"
                                    f"**Status:** ✅ Active (Not Locked) • Open to Join & Claim"
                                ),
                            )
                            embed.set_footer(text="Claim this group first before hosting a giveaway for it!")
                            try:
                                await channel.send(embed=embed)
                            except discord.HTTPException:
                                pass

                    await asyncio.sleep(0.35)

                await asyncio.sleep(1.2)
        except asyncio.CancelledError:
            pass
        finally:
            stats["running"] = False

    # ---------- Giveaway Helpers ----------

    async def get_qualified_pool(
        self, guild: discord.Guild, gw: dict, exclude_ids: set[int] | None = None
    ) -> tuple[dict[int, int], int]:
        exclude = exclude_ids or set()
        qualified: dict[int, int] = {}
        disqualified = 0

        for uid in gw["entries"]:
            if uid in exclude:
                continue
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except discord.HTTPException:
                    disqualified += 1
                    continue

            is_worthy, _, weight = evaluate_member(member, gw)
            if is_worthy:
                qualified[uid] = weight
            else:
                disqualified += 1

        return qualified, disqualified

    async def finish_giveaway(self, msg_id: str) -> str:
        gw = self.giveaways.get(msg_id)
        if not gw or gw["ended"]:
            return "Giveaway not found or already ended."

        gw["ended"] = True
        gw["end_time"] = min(gw["end_time"], int(time.time()))

        guild = self.get_guild(gw["guild_id"])
        if guild is None:
            try:
                guild = await self.fetch_guild(gw["guild_id"])
            except discord.HTTPException:
                save_giveaways(self.giveaways)
                return "Could not fetch server."

        qualified_pool, disqualified = await self.get_qualified_pool(guild, gw)
        chosen_ids = pick_weighted_winners(qualified_pool, gw["winners"])
        gw["winner_ids"] = chosen_ids
        save_giveaways(self.giveaways)

        winners_mentions = [f"<@{uid}>" for uid in chosen_ids]
        channel = self.get_channel(gw["channel_id"])
        if channel is None:
            try:
                channel = await self.fetch_channel(gw["channel_id"])
            except discord.HTTPException:
                return "Could not access giveaway channel."

        if isinstance(channel, discord.TextChannel):
            try:
                msg = await channel.fetch_message(int(msg_id))
                await msg.edit(
                    embed=build_giveaway_embed(gw, winners_mentions, qualified_count=len(qualified_pool)),
                    view=GiveawayView(disabled=True),
                )
                if winners_mentions:
                    await msg.reply(
                        f"🎉 Congratulations {', '.join(winners_mentions)}! You won **{gw['prize']}**!\n"
                        f"*(Verified from **{len(qualified_pool)}** qualified entrants; **{disqualified}** did not meet requirements.)*"
                    )
                else:
                    await msg.reply(
                        f"The giveaway for **{gw['prize']}** ended with **0** qualified winners "
                        f"({disqualified} entrant(s) failed the requirements)."
                    )
            except discord.HTTPException:
                pass

        return f"Ended **{gw['prize']}** ({len(qualified_pool)} qualified, {disqualified} disqualified)."

    @tasks.loop(seconds=10)
    async def check_giveaways(self):
        if self.dirty:
            save_giveaways(self.giveaways)
            self.dirty = False

        now = int(time.time())
        expired = [mid for mid, gw in list(self.giveaways.items()) if not gw["ended"] and gw["end_time"] <= now]
        for mid in expired:
            await self.finish_giveaway(mid)

    @check_giveaways.before_loop
    async def before_check_giveaways(self):
        await self.wait_until_ready()


bot = GiveawayBot()


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    guild_id = message.guild.id
    uid_str = str(message.author.id)
    for gw in bot.giveaways.values():
        if not gw["ended"] and gw["guild_id"] == guild_id and gw.get("min_messages", 0) > 0:
            counts = gw.setdefault("message_counts", {})
            counts[uid_str] = counts.get(uid_str, 0) + 1
            bot.dirty = True

    await bot.process_commands(message)


# ================= GIVEAWAY COMMANDS =================

@bot.tree.command(name="gstart", description="Start a giveaway with automatic requirement verification.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    prize="What you are giving away",
    duration="Length (e.g. 30s, 10m, 2h, 1d, 1d12h)",
    winners="Number of winners (default: 1)",
    required_role="Role required to win",
    min_messages="Messages a user must send in the server before it ends",
    min_server_days="Minimum days the user must have been in this server",
    min_account_days="Minimum Discord account age in days (blocks alts)",
    bonus_role="Role that gets extra entry chances",
    bonus_entries="How many extra entries the bonus role gets (default: 2)",
    blocked_role="Role that is disqualified from entering/winning",
)
async def gstart(
    interaction: discord.Interaction,
    prize: str,
    duration: str,
    winners: app_commands.Range[int, 1, 20] = 1,
    required_role: discord.Role | None = None,
    min_messages: app_commands.Range[int, 0, 5000] = 0,
    min_server_days: app_commands.Range[int, 0, 3650] = 0,
    min_account_days: app_commands.Range[int, 0, 3650] = 0,
    bonus_role: discord.Role | None = None,
    bonus_entries: app_commands.Range[int, 1, 20] = 2,
    blocked_role: discord.Role | None = None,
):
    seconds = parse_duration(duration)
    if seconds is None:
        await interaction.response.send_message(
            "Invalid duration. Use formats like `30s`, `10m`, `2h`, `1d`, or `1d12h` (minimum 10s).",
            ephemeral=True,
        )
        return

    gw = {
        "channel_id": interaction.channel_id,
        "guild_id": interaction.guild_id,
        "prize": prize,
        "winners": winners,
        "host_id": interaction.user.id,
        "end_time": int(time.time()) + seconds,
        "required_role_id": required_role.id if required_role else None,
        "blocked_role_id": blocked_role.id if blocked_role else None,
        "min_messages": min_messages,
        "min_server_days": min_server_days,
        "min_account_days": min_account_days,
        "bonus_role_id": bonus_role.id if bonus_role else None,
        "bonus_entries": bonus_entries if bonus_role else 0,
        "message_counts": {},
        "entries": [],
        "winner_ids": [],
        "ended": False,
    }

    await interaction.response.send_message("Giveaway created with requirement checks active!", ephemeral=True)
    msg = await interaction.channel.send(embed=build_giveaway_embed(gw), view=GiveawayView())
    bot.giveaways[str(msg.id)] = gw
    save_giveaways(bot.giveaways)


@bot.tree.command(name="gend", description="End an active giveaway early and verify worthy winners.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(message_id="The Message ID of the giveaway")
async def gend(interaction: discord.Interaction, message_id: str):
    await interaction.response.defer(ephemeral=True)
    result = await bot.finish_giveaway(message_id.strip())
    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(name="greroll", description="Pick a new qualified winner for an ended giveaway.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(message_id="The Message ID of the ended giveaway")
async def greroll(interaction: discord.Interaction, message_id: str):
    await interaction.response.defer()
    gw = bot.giveaways.get(message_id.strip())
    if not gw:
        await interaction.followup.send("Giveaway not found.", ephemeral=True)
        return
    if not gw["ended"]:
        await interaction.followup.send("That giveaway hasn't ended yet. Use `/gend` first.", ephemeral=True)
        return
    if not interaction.guild:
        return

    previous_winners = set(gw.get("winner_ids", []))
    qualified_pool, _ = await bot.get_qualified_pool(interaction.guild, gw, exclude_ids=previous_winners)
    if not qualified_pool:
        await interaction.followup.send("No remaining qualified entrants left to reroll.")
        return

    new_winner = pick_weighted_winners(qualified_pool, 1)[0]
    gw.setdefault("winner_ids", []).append(new_winner)
    save_giveaways(bot.giveaways)

    await interaction.followup.send(f"🎉 New verified winner for **{gw['prize']}**: <@{new_winner}>!")


# ================= ROBLOX UNCLAIMED GROUP FINDER COMMANDS =================

@bot.tree.command(name="gfind_start", description="Scan for active, unclaimed Roblox groups with public Robux funds.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    min_robux="Minimum public Robux funds required (default: 100)",
    channel="Channel to post verified hits (defaults to current channel — use a private staff channel)",
    min_id="Lowest Roblox Group ID to scan (default: 1000000)",
    max_id="Highest Roblox Group ID to scan (default: 17000000)",
)
async def gfind_start(
    interaction: discord.Interaction,
    min_robux: app_commands.Range[int, 0, 1_000_000] = 100,
    channel: discord.TextChannel | None = None,
    min_id: app_commands.Range[int, 1, 50_000_000] = 1_000_000,
    max_id: app_commands.Range[int, 1, 50_000_000] = 17_000_000,
):
    if bot.scanner_task and not bot.scanner_task.done():
        await interaction.response.send_message(
            "A group scan is already running. Use `/gfind_status` to check progress or `/gfind_stop` to stop it.",
            ephemeral=True,
        )
        return
    if min_id >= max_id:
        await interaction.response.send_message("`min_id` must be smaller than `max_id`.", ephemeral=True)
        return

    target_channel = channel or interaction.channel
    bot.scanner_task = asyncio.create_task(
        bot.run_group_scanner(target_channel.id, min_robux, min_id, max_id)
    )
    await interaction.response.send_message(
        f"✅ Started scanning Roblox groups (`{min_id:,}` – `{max_id:,}`).\n"
        f"• **Filter:** Unclaimed (`owner = None`), Active (`isLocked = False`), Open (`publicEntryAllowed = True`), **≥ {min_robux:,} public Robux**\n"
        f"• **Alert Channel:** {target_channel.mention}",
        ephemeral=True,
    )


@bot.tree.command(name="gfind_stop", description="Stop the running Roblox unclaimed group scanner.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def gfind_stop(interaction: discord.Interaction):
    if not bot.scanner_task or bot.scanner_task.done():
        await interaction.response.send_message("No group scanner is currently running.", ephemeral=True)
        return

    bot.scanner_stats["running"] = False
    bot.scanner_task.cancel()
    await interaction.response.send_message(
        f"🛑 Group scanner stopped. Total checked: **{bot.scanner_stats['scanned']:,}** | Hits: **{bot.scanner_stats['hits']}**.",
        ephemeral=True,
    )


@bot.tree.command(name="gfind_status", description="Check live stats of the Roblox unclaimed group scanner.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def gfind_status(interaction: discord.Interaction):
    s = bot.scanner_stats
    state = "🟢 Running" if s["running"] else "🔴 Stopped"
    await interaction.response.send_message(
        f"**Roblox Group Scanner — {state}**\n"
        f"• **IDs Scanned:** `{s['scanned']:,}`\n"
        f"• **Active Unclaimed Found:** `{s['unclaimed_active']:,}`\n"
        f"• **Hits (≥ {s['min_robux']:,} R$):** `{s['hits']}`\n"
        f"• **Rate-Limit Pauses:** `{s['rate_limits']}`",
        ephemeral=True,
    )


@bot.tree.command(name="gcheck", description="Verify a single Roblox Group ID (active, unclaimed, and public Robux).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(group_id="The Roblox Group ID to inspect")
async def gcheck(interaction: discord.Interaction, group_id: app_commands.Range[int, 1, 999_999_999]):
    await interaction.response.defer(ephemeral=True)
    report, rate_limited = await bot.inspect_roblox_group(group_id)

    if rate_limited:
        await interaction.followup.send("⚠️ Roblox API rate-limited this request. Try again in a few seconds.", ephemeral=True)
        return
    if not report:
        await interaction.followup.send(f"❌ Group `{group_id}` does not exist or could not be fetched.", ephemeral=True)
        return

    status_locked = "❌ Deactivated / Locked" if report["is_locked"] else "✅ Active"
    status_owner = "✅ Unclaimed" if report["owner"] is None else f"❌ Owned by `{report['owner'].get('username', 'Unknown')}`"
    status_entry = "✅ Open to Join" if report["public_entry"] else "❌ Closed / Approval Required"
    funds_text = f"**{report['robux']:,} Robux**" if report["robux"] is not None else "🔒 Private / Hidden"

    claimable = (not report["is_locked"]) and (report["owner"] is None) and report["public_entry"]
    embed = discord.Embed(
        title=f"{report['name']} (`{report['id']}`)",
        url=report["url"],
        color=discord.Color.green() if claimable else discord.Color.orange(),
        description=(
            f"**Group Status:** {status_locked}\n"
            f"**Ownership:** {status_owner}\n"
            f"**Entry:** {status_entry}\n"
            f"**Public Funds:** {funds_text}\n"
            f"**Members:** `{report['members']:,}`"
        ),
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    msg = f"Error: {error}"
    if isinstance(error, app_commands.MissingPermissions):
        msg = "You need the **Manage Server** permission to run this command."
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


@bot.event
async def on_ready():
    print(f"[Bot] Logged in as {bot.user} (ID: {bot.user.id})")


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable.")
    bot.run(TOKEN)
