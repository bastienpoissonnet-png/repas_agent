"""Bot Discord MealOps V2 : organisation des repas, vrais prix Leclerc/Monoprix & mémoire SQLite.

Fonctionnalités :
- Écoute hybride dans DISCORD_CHANNEL_ID (messages libres, photos de tickets/prospectus,
  boutons interactifs sur le planning, et Slash commands).
- Zéro faux catalogue : prix issus des tickets (Gemini Vision), promos ponctuelles,
  Open Prices (OpenFoodFacts) ou estimation explicitement marquée '~ Estimé'.
- Comparateur 1 magasin par course (E.Leclerc vs Monoprix).
- Tâches 24/7 : rappel le dimanche à 19h (Europe/Paris) + synchro hebdo Open Prices.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, time as dt_time
from typing import Dict, List, Literal, Optional, Set
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from database import RepasDB, STORE_LABELS, VALID_STORES
from google_tasks_client import GoogleTasksClient
from meal_planner import MealPlanner, WeeklyPlan
from open_prices_client import OpenPricesClient
from vision_parser import ImageParseResultSchema, VisionParser

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("repas_bot")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
def _parse_int_env(name: str) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        logger.error("%s invalide : %s", name, raw)
        return None


PRIMARY_CHANNEL_ID = _parse_int_env("DISCORD_CHANNEL_ID")
FANNY_CHANNEL_ID = _parse_int_env("FANNY_CHANNEL_ID")

ALLOWED_CHANNEL_IDS: Set[int] = set()
if PRIMARY_CHANNEL_ID:
    ALLOWED_CHANNEL_IDS.add(PRIMARY_CHANNEL_ID)
if FANNY_CHANNEL_ID:
    ALLOWED_CHANNEL_IDS.add(FANNY_CHANNEL_ID)
for _raw_cid in os.getenv("DISCORD_CHANNEL_IDS", "").split(","):
    _raw_cid = _raw_cid.strip()
    if _raw_cid.isdigit():
        ALLOWED_CHANNEL_IDS.add(int(_raw_cid))

# Alias de compatibilité
DISCORD_CHANNEL_ID = PRIMARY_CHANNEL_ID

PARIS_TZ = ZoneInfo("Europe/Paris")

SOURCE_BADGES: Dict[str, str] = {
    "ticket": "🧾 Ticket",
    "promo": "🏷️ Promo",
    "open_prices": "🌐 Open Prices",
    "estimated": "~ Estimé",
}

DAY_COLORS: Dict[str, int] = {
    "lundi": 0x3498DB,
    "mardi": 0x9B59B6,
    "mercredi": 0xE67E22,
    "jeudi": 0xE74C3C,
}

DEPT_ICONS: Dict[str, str] = {
    "Fruits & Légumes": "🥦",
    "Boucherie & Volaille": "🍗",
    "Poissonnerie": "🐟",
    "Crèmerie & Fromages": "🧀",
    "Épicerie salée": "🍝",
    "Surgelés": "🧊",
}

_FREEFORM_TRIGGERS = (
    "ce week-end",
    "ce weekend",
    "j'ai",
    "j’ai",
    "il me reste",
    "cette semaine",
    "planning",
    "lundi",
    "mardi",
    "mercredi",
    "jeudi",
)

# Instances initialisées à la demande (évite de créer un fichier SQLite à l'import)
_db: Optional[RepasDB] = None
_vision_parser: Optional[VisionParser] = None
_open_prices: Optional[OpenPricesClient] = None
_google_tasks: Optional[GoogleTasksClient] = None
_last_reminder_message_ids: Dict[int, int] = {}


def _channel_preset(channel_id: int) -> str:
    return "fanny" if FANNY_CHANNEL_ID and channel_id == FANNY_CHANNEL_ID else "default"


def get_db() -> RepasDB:
    global _db
    if _db is None:
        default_cid = str(PRIMARY_CHANNEL_ID) if PRIMARY_CHANNEL_ID else "default"
        _db = RepasDB(default_channel_id=default_cid)
        for cid in ALLOWED_CHANNEL_IDS:
            _db.ensure_channel_initialized(str(cid), preset=_channel_preset(cid))
    return _db


def get_vision_parser() -> VisionParser:
    global _vision_parser
    if _vision_parser is None:
        _vision_parser = VisionParser()
    return _vision_parser


def get_open_prices_client() -> OpenPricesClient:
    global _open_prices
    if _open_prices is None:
        _open_prices = OpenPricesClient()
    return _open_prices


def get_google_tasks_client() -> GoogleTasksClient:
    global _google_tasks
    if _google_tasks is None:
        _google_tasks = GoogleTasksClient()
    return _google_tasks


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


# =====================================================================
# Utilitaires de mise en forme Discord
# =====================================================================

def _chunk_lines(lines: List[str], limit: int = 1000) -> List[str]:
    """Regroupe des lignes en blocs ≤ limit caractères (limite Discord : 1024)."""
    chunks: List[str] = []
    current = ""
    for line in lines:
        line = line[:limit]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or ["—"]


def _format_source_badge(source: str, promo_details: str = "") -> str:
    badge = SOURCE_BADGES.get(source, "~ Estimé")
    if source == "promo" and promo_details:
        return f"{badge} ({promo_details})"
    return badge


def _dept_icon(dept: str) -> str:
    for key, icon in DEPT_ICONS.items():
        if key.lower() in dept.lower() or dept.lower() in key.lower():
            return icon
    return "📦"


def _is_allowed_channel(channel_id: Optional[int]) -> bool:
    if not ALLOWED_CHANNEL_IDS:
        return True
    return channel_id in ALLOWED_CHANNEL_IDS


async def _ensure_channel_interaction(interaction: discord.Interaction) -> bool:
    if _is_allowed_channel(interaction.channel_id):
        if interaction.channel_id is not None:
            get_db().ensure_channel_initialized(
                str(interaction.channel_id),
                preset=_channel_preset(interaction.channel_id),
            )
        return True
    salons = ", ".join(f"<#{cid}>" for cid in sorted(ALLOWED_CHANNEL_IDS))
    await interaction.response.send_message(
        f"Ce bot s'utilise uniquement dans : {salons}.",
        ephemeral=True,
    )
    return False


# =====================================================================
# Générateurs d'Embeds
# =====================================================================

def create_intro_embed(plan: WeeklyPlan) -> discord.Embed:
    store_label = STORE_LABELS.get(plan.selected_store, plan.selected_store)
    end_day = plan.schedule[-1].day if plan.schedule else "Jeudi soir"
    has_lunches = any(s.meal_type == "Déjeuner" for s in plan.schedule)
    mode_label = "Tupperware ×2" if has_lunches else "Dîners uniquement"
    desc_lines = [
        f"Période : **{plan.start_day} ➔ {end_day}**",
        f"Magasin sélectionné : **{store_label}** *(estimation panier : ~{plan.total_estimated_price:.2f} €)*",
    ]
    if plan.weekend_items_used:
        items_str = ", ".join(f"`{w}`" for w in plan.weekend_items_used)
        desc_lines.append(f"🏠 **Restes / denrées intégrés :** {items_str}")

    color = 0xF39C12 if plan.used_fallback else 0xE60012
    embed = discord.Embed(
        title=f"🍱 Votre Planning de Repas ({mode_label})",
        description="\n".join(desc_lines),
        color=color,
    )
    if plan.used_fallback:
        reason = plan.fallback_reason or "Gemini indisponible"
        embed.add_field(
            name="⚠️ Mode secours local activé",
            value=(
                f"Ce planning a été généré sans l'IA Gemini (`{reason}`). "
                "Les recettes viennent du catalogue local équilibré."
            ),
            inline=False,
        )
    return embed


def create_daily_embed_for_pair(plan: WeeklyPlan, dinner_day: str, lunch_day: str) -> Optional[discord.Embed]:
    slots_by_day = {slot.day: slot for slot in plan.schedule}
    dinner_slot = slots_by_day.get(dinner_day)
    lunch_slot = slots_by_day.get(lunch_day)
    if not dinner_slot:
        return None

    day_name = dinner_day.split()[0].lower()
    title = (
        f"🗓️ {dinner_day.split()[0]} soir & {lunch_day.split()[0]} midi"
        if lunch_slot is not None
        else f"🗓️ {dinner_day}"
    )
    embed = discord.Embed(
        title=title,
        color=DAY_COLORS.get(day_name, 0x3498DB),
    )

    dinner_icon = "🍳" if dinner_slot.is_cooked else "♨️"
    dinner_prep = f"⏱️ ~{dinner_slot.prep_time_min} min" if dinner_slot.prep_time_min else "Prêt à réchauffer"
    dinner_utensils = f" | 🍳 {dinner_slot.utensils}" if dinner_slot.utensils else ""
    dinner_cost = f" | 💶 ~{dinner_slot.cost_per_portion:.2f} €/repas" if dinner_slot.cost_per_portion else ""
    dinner_kcal = f" | 🔥 ~{dinner_slot.estimated_kcal} kcal" if dinner_slot.estimated_kcal > 0 else ""
    balance_line = f"\n🥗 *{dinner_slot.balanced_summary}*" if dinner_slot.balanced_summary else ""
    dinner_info = (
        f"**{dinner_slot.dish_title}**\n"
        f"*{dinner_prep}{dinner_utensils}{dinner_cost}{dinner_kcal}*{balance_line}\n"
        f"↳ {dinner_slot.notes}"
    )
    embed.add_field(name=f"{dinner_icon} Dîner ({dinner_day})", value=dinner_info[:1024], inline=False)

    if dinner_slot.ingredients:
        portions_label = "1 portion" if dinner_slot.portions == 1 else "2 portions"
        for i, chunk in enumerate(_chunk_lines([f"• {ing}" for ing in dinner_slot.ingredients])):
            embed.add_field(
                name=f"🧺 Ingrédients ({portions_label})" if i == 0 else "🧺 Ingrédients (suite)",
                value=chunk,
                inline=False,
            )
    if dinner_slot.steps:
        numbered = [f"**{n}.** {step}" for n, step in enumerate(dinner_slot.steps, start=1)]
        for i, chunk in enumerate(_chunk_lines(numbered)):
            embed.add_field(
                name="👨‍🍳 Recette pas à pas" if i == 0 else "👨‍🍳 Recette (suite)",
                value=chunk,
                inline=False,
            )

    if lunch_slot is not None:
        lunch_info = f"**{lunch_slot.dish_title}**\n↳ *{lunch_slot.notes}*"
        embed.add_field(name=f"🥡 Déjeuner ({lunch_day})", value=lunch_info[:1024], inline=False)
        embed.set_footer(text="Règle Tupperware ×2 : 1 dîner = 1 repas soir + 1 midi (0 min cuisine)")
    else:
        embed.set_footer(text="Dîner uniquement (1 portion) — précise un midi si tu as besoin d'un tupperware")
    return embed


def create_daily_embeds(plan: WeeklyPlan) -> List[discord.Embed]:
    days_order = [
        ("Lundi soir", "Mardi midi"),
        ("Mardi soir", "Mercredi midi"),
        ("Mercredi soir", "Jeudi midi"),
        ("Jeudi soir", "Vendredi midi"),
    ]
    embeds: List[discord.Embed] = []
    for dinner_day, lunch_day in days_order:
        emb = create_daily_embed_for_pair(plan, dinner_day, lunch_day)
        if emb is not None:
            embeds.append(emb)
    return embeds


def create_shopping_embed(plan: WeeklyPlan, store: Optional[str] = None) -> discord.Embed:
    active_store = store if store in VALID_STORES else plan.selected_store
    if active_store not in VALID_STORES:
        active_store = "leclerc"
    store_label = STORE_LABELS[active_store]
    comp = plan.comparison

    rec_label = STORE_LABELS.get(comp.recommended_store, comp.recommended_store)
    comp_line = (
        f"🏪 **E.Leclerc :** ~{comp.leclerc_total:.2f} € "
        f"({comp.leclerc_real_count}/{comp.total_items} prix réels)  |  "
        f"**Monoprix :** ~{comp.monoprix_total:.2f} € "
        f"({comp.monoprix_real_count}/{comp.total_items} prix réels)"
    )
    active_total = comp.monoprix_total if active_store == "monoprix" else comp.leclerc_total

    embed = discord.Embed(
        title=f"🛒 Liste de Courses — {store_label}",
        description=(
            f"{comp_line}\n"
            f"📌 Magasin le moins cher estimé : **{rec_label}** — Vue affichée : **{store_label}** (~{active_total:.2f} €)"
        ),
        color=0x2ECC71 if active_store == comp.recommended_store else 0x3498DB,
    )

    if plan.pantry_staples_used:
        pantry_text = "• " + "\n• ".join(plan.pantry_staples_used)
        embed.add_field(
            name="🌾 Déjà dans votre placard (non ajoutés)",
            value=pantry_text[:1024],
            inline=False,
        )

    if not plan.shopping_list:
        embed.add_field(
            name="🎉 Rien à acheter !",
            value="Votre placard et les restes du week-end couvrent tout.",
            inline=False,
        )
        return embed

    by_dept: Dict[str, List[str]] = {}
    for item in plan.shopping_list:
        dept = item.department or "Autres"
        price, source, promo_details = item.price_for(active_store)
        badge = _format_source_badge(source, promo_details)
        qty_str = f" *({item.quantity})*" if item.quantity else ""
        line = f"• {item.name}{qty_str} — **{price:.2f} €** [{badge}]"
        by_dept.setdefault(dept, []).append(line)

    for dept, lines in by_dept.items():
        for i, chunk in enumerate(_chunk_lines(lines)):
            embed.add_field(
                name=f"{_dept_icon(dept)} {dept}" if i == 0 else f"{_dept_icon(dept)} {dept} (suite)",
                value=chunk,
                inline=False,
            )

    embed.set_footer(text="Sources : 🧾 Ticket | 🏷️ Promo | 🌐 Open Prices | ~ Estimé")
    return embed


def create_receipt_preview_embed(parsed: ImageParseResultSchema) -> discord.Embed:
    doc_label = "Ticket de caisse" if parsed.doc_type == "ticket" else "Prospectus / Promo"
    store_label = STORE_LABELS.get(parsed.store, "Magasin non détecté")
    total = sum(
        (it.line_total if it.line_total > 0 else round(it.price * max(1, it.quantity_bought), 2))
        for it in parsed.items
    )

    desc = (
        f"Type : **{doc_label}** | Magasin détecté : **{store_label}**\n"
        f"Date : **{parsed.observed_date}**"
    )
    if parsed.doc_type == "promo" and parsed.promo_expires_at:
        desc += f" *(expire le {parsed.promo_expires_at})*"
    if parsed.summary:
        desc += f"\n*{parsed.summary}*"

    embed = discord.Embed(
        title=f"📸 Aperçu — {doc_label} ({len(parsed.items)} articles)",
        description=desc,
        color=0xF1C40F,
    )

    lines = []
    for it in parsed.items[:40]:
        qty = f" ({it.unit_quantity})" if it.unit_quantity else ""
        promo = f" — 🏷️ {it.promo_details}" if it.promo_details else ""
        if it.quantity_bought > 1:
            line_tot = it.line_total if it.line_total > 0 else round(it.price * it.quantity_bought, 2)
            price_str = f"**{it.price:.2f} € / unité** *(×{it.quantity_bought} → {line_tot:.2f} €)*"
        else:
            price_str = f"**{it.price:.2f} €**"
        lines.append(f"• {it.name}{qty} : {price_str} *[{it.department}]*{promo}")

    for i, chunk in enumerate(_chunk_lines(lines)):
        embed.add_field(
            name="Articles détectés" if i == 0 else "Articles (suite)",
            value=chunk,
            inline=False,
        )

    embed.add_field(name="Total des lignes lues", value=f"**{total:.2f} €**", inline=False)
    embed.set_footer(text="Seul le prix UNITAIRE est enregistré en base SQLite. Utilisez ✏️ pour corriger si besoin.")
    return embed


# =====================================================================
# Vues interactives (boutons, sélecteurs, modals)
# =====================================================================

class SwapReasonModal(discord.ui.Modal, title="Changer un jour"):
    reason_input = discord.ui.TextInput(
        label="Contrainte ou envie (optionnel)",
        placeholder="Ex : sans poisson, végétarien, envie de pâtes...",
        required=False,
        max_length=150,
    )

    def __init__(self, plan_view: "PlanActionView", dinner_day: str):
        super().__init__()
        self.plan_view = plan_view
        self.dinner_day = dinner_day

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        reason = str(self.reason_input.value or "").strip()
        try:
            await self.plan_view.apply_swap(self.dinner_day, reason)
            await interaction.followup.send(
                f"✅ Le planning de **{self.dinner_day}** et la liste de courses ont été mis à jour.",
                ephemeral=True,
            )
        except Exception as exc:
            logger.exception("Erreur lors du swap de %s : %s", self.dinner_day, exc)
            await interaction.followup.send(
                f"⚠️ Impossible de changer ce jour : `{exc}`",
                ephemeral=True,
            )


class SwapDaySelect(discord.ui.Select):
    def __init__(self, plan_view: "PlanActionView", dinner_days: List[str]):
        options = [discord.SelectOption(label=d, value=d) for d in dinner_days[:25]]
        super().__init__(placeholder="Choisis le soir à remplacer...", options=options)
        self.plan_view = plan_view

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen_day = self.values[0]
        await interaction.response.send_modal(SwapReasonModal(self.plan_view, chosen_day))


class SwapDayView(discord.ui.View):
    def __init__(self, plan_view: "PlanActionView", dinner_days: List[str]):
        super().__init__(timeout=120)
        self.add_item(SwapDaySelect(plan_view, dinner_days))


class FavoriteSelect(discord.ui.Select):
    def __init__(self, dish_titles: List[str], channel_id: Optional[str] = None):
        options = [
            discord.SelectOption(label=t[:95], value=t[:95])
            for t in dish_titles[:25]
        ]
        super().__init__(placeholder="Choisis un plat à ajouter/retirer des favoris...", options=options)
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        dish = self.values[0]
        is_fav = get_db().toggle_favorite(dish, channel_id=self.channel_id)
        msg = f"⭐ **{dish}** ajouté aux favoris !" if is_fav else f"Favori retiré pour **{dish}**."
        await interaction.response.send_message(msg, ephemeral=True)


class FavoriteView(discord.ui.View):
    def __init__(self, dish_titles: List[str], channel_id: Optional[str] = None):
        super().__init__(timeout=120)
        self.add_item(FavoriteSelect(dish_titles, channel_id=channel_id))


class PlanActionView(discord.ui.View):
    """Boutons interactifs attachés au message de liste de courses."""

    def __init__(
        self,
        plan: WeeklyPlan,
        day_messages: Dict[str, discord.Message],
        channel_id: Optional[str] = None,
        shopping_message: Optional[discord.Message] = None,
    ):
        super().__init__(timeout=86400)
        self.plan = plan
        self.day_messages = day_messages
        self.channel_id = str(channel_id) if channel_id is not None else None
        self.shopping_message = shopping_message
        self._update_store_button()

    def _other_store(self) -> str:
        return "monoprix" if self.plan.selected_store == "leclerc" else "leclerc"

    def _update_store_button(self) -> None:
        other = self._other_store()
        self.toggle_store_btn.label = f"Voir {STORE_LABELS[other]}"

    async def apply_swap(self, dinner_day: str, reason: str) -> None:
        loop = asyncio.get_running_loop()
        planner = MealPlanner(db=get_db(), channel_id=self.channel_id)
        updated = await loop.run_in_executor(None, planner.swap_day, self.plan, dinner_day, reason)
        self.plan = updated

        # Mettre à jour uniquement l'embed du jour remplacé
        target_msg = self.day_messages.get(dinner_day)
        if target_msg is not None:
            pair_map = {
                "Lundi soir": "Mardi midi",
                "Mardi soir": "Mercredi midi",
                "Mercredi soir": "Jeudi midi",
                "Jeudi soir": "Vendredi midi",
            }
            lunch_day = pair_map.get(dinner_day, "")
            new_day_embed = create_daily_embed_for_pair(self.plan, dinner_day, lunch_day)
            if new_day_embed is not None:
                await target_msg.edit(embed=new_day_embed)

        # Mettre à jour l'embed des courses
        if self.shopping_message is not None:
            self._update_store_button()
            await self.shopping_message.edit(
                embed=create_shopping_embed(self.plan),
                view=self,
            )

    @discord.ui.button(label="Changer un jour", style=discord.ButtonStyle.primary, emoji="🔄")
    async def swap_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cooked_days = [s.day for s in self.plan.schedule if s.is_cooked]
        if not cooked_days:
            await interaction.response.send_message(
                "Aucun dîner cuisiné à remplacer dans ce planning.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "Quel soir veux-tu modifier ?",
            view=SwapDayView(self, cooked_days),
            ephemeral=True,
        )

    @discord.ui.button(label="Voir Monoprix", style=discord.ButtonStyle.secondary, emoji="🏪")
    async def toggle_store_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        new_store = self._other_store()
        self.plan.sync_total_for_store(new_store)
        self._update_store_button()
        await interaction.response.edit_message(
            embed=create_shopping_embed(self.plan, store=new_store),
            view=self,
        )

    @discord.ui.button(label="Valider le planning", style=discord.ButtonStyle.success, emoji="✅")
    async def validate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        db = get_db()
        saved = 0
        for slot in self.plan.schedule:
            if slot.is_cooked:
                db.add_meal_history(
                    dish_title=slot.dish_title,
                    day_label=slot.day,
                    cost_per_portion=slot.cost_per_portion,
                    ingredients=slot.ingredients,
                    steps=slot.steps,
                    channel_id=self.channel_id,
                )
                saved += 1
        button.disabled = True
        button.label = "Validé"
        await interaction.response.edit_message(view=self)

        msg = f"✅ **{saved} repas** enregistrés dans l'historique (évités pendant 3 semaines)."
        profile = db.get_profile(channel_id=self.channel_id)
        gtasks_enabled = profile.get("google_tasks_enabled", "false").lower() == "true"
        gtasks = get_google_tasks_client()
        if gtasks_enabled and gtasks.is_configured:
            try:
                loop = asyncio.get_running_loop()
                res = await loop.run_in_executor(None, gtasks.sync_plan, self.plan)
                msg += (
                    f"\n📋 **{res['tasks_created']} tâches** synchronisées dans Google Tasks "
                    f"(**{res['list_name']}** — {STORE_LABELS.get(res['store'], res['store'])})."
                )
            except Exception as exc:
                logger.exception("Erreur synchro Google Tasks : %s", exc)
                msg += f"\n⚠️ Synchro Google Tasks échouée : `{exc}`"

        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Favori", style=discord.ButtonStyle.secondary, emoji="⭐")
    async def favorite_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        dishes = [s.dish_title for s in self.plan.schedule if s.is_cooked]
        if not dishes:
            await interaction.response.send_message("Aucun plat à mettre en favori.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Quel plat veux-tu marquer en favori ?",
            view=FavoriteView(dishes, channel_id=self.channel_id),
            ephemeral=True,
        )


class EditReceiptItemModal(discord.ui.Modal, title="Corriger un article"):
    def __init__(self, confirm_view: "ReceiptConfirmView", item_index: int):
        super().__init__()
        self.confirm_view = confirm_view
        self.item_index = item_index
        item = confirm_view.parsed.items[item_index]

        self.name_input = discord.ui.TextInput(
            label="Nom du produit",
            default=item.name[:100],
            max_length=100,
        )
        self.price_input = discord.ui.TextInput(
            label="Prix unitaire (€) — 0 pour retirer",
            default=f"{item.price:.2f}",
            max_length=16,
        )
        self.qty_input = discord.ui.TextInput(
            label="Quantité achetée (ex: 2 si x2)",
            default=str(max(1, item.quantity_bought)),
            max_length=6,
        )
        self.add_item(self.name_input)
        self.add_item(self.price_input)
        self.add_item(self.qty_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_price = str(self.price_input.value or "").strip().replace(",", ".")
        raw_qty = str(self.qty_input.value or "1").strip()
        new_name = str(self.name_input.value or "").strip()

        try:
            new_price = round(float(raw_price), 2)
        except ValueError:
            await interaction.response.send_message(
                "⚠️ Prix invalide (ex. `1.89` ou `0` pour supprimer la ligne).",
                ephemeral=True,
            )
            return

        try:
            new_qty = max(1, int(raw_qty))
        except ValueError:
            await interaction.response.send_message(
                "⚠️ Quantité achetée invalide (entier ≥ 1).",
                ephemeral=True,
            )
            return

        if self.item_index >= len(self.confirm_view.parsed.items):
            await interaction.response.send_message(
                "Cet article a déjà été retiré.",
                ephemeral=True,
            )
            return

        if new_price <= 0:
            removed = self.confirm_view.parsed.items.pop(self.item_index)
            feedback = f"🗑️ **{removed.name}** retiré de l'aperçu."
        else:
            item = self.confirm_view.parsed.items[self.item_index]
            if new_name:
                item.name = new_name
            item.price = new_price
            item.quantity_bought = new_qty
            item.line_total = round(new_price * new_qty, 2)
            feedback = f"✅ **{item.name}** mis à jour : **{item.price:.2f} € / unité** (×{item.quantity_bought})."

        if self.confirm_view.preview_message is not None:
            await self.confirm_view.preview_message.edit(
                embed=create_receipt_preview_embed(self.confirm_view.parsed),
                view=self.confirm_view,
            )
        await interaction.response.send_message(feedback, ephemeral=True)


class EditReceiptSelect(discord.ui.Select):
    def __init__(self, confirm_view: "ReceiptConfirmView"):
        options = [
            discord.SelectOption(
                label=f"{idx + 1}. {it.name} ({it.price:.2f} €)"[:100],
                value=str(idx),
            )
            for idx, it in enumerate(confirm_view.parsed.items[:25])
        ]
        super().__init__(placeholder="Choisis l'article à corriger ou retirer...", options=options)
        self.confirm_view = confirm_view

    async def callback(self, interaction: discord.Interaction) -> None:
        idx = int(self.values[0])
        await interaction.response.send_modal(EditReceiptItemModal(self.confirm_view, idx))


class EditReceiptSelectView(discord.ui.View):
    def __init__(self, confirm_view: "ReceiptConfirmView"):
        super().__init__(timeout=120)
        self.add_item(EditReceiptSelect(confirm_view))


class ReceiptConfirmView(discord.ui.View):
    """Boutons de validation/correction avant écriture des prix extraits d'une photo ou d'un PDF."""

    def __init__(
        self,
        parsed: ImageParseResultSchema,
        preview_message: Optional[discord.Message] = None,
    ):
        super().__init__(timeout=3600)
        self.parsed = parsed
        self.preview_message = preview_message

    async def _save_for_store(self, interaction: discord.Interaction, store: str) -> None:
        if not self.parsed.items:
            await interaction.response.send_message(
                "Aucun article restant à enregistrer.", ephemeral=True
            )
            return

        db = get_db()
        source = "promo" if self.parsed.doc_type == "promo" else "ticket"
        items_to_save = [
            {
                "display_name": it.name,
                "store": store,
                "price": it.price,
                "unit_quantity": it.unit_quantity,
                "department": it.department,
                "source": source,
                "promo_details": it.promo_details,
                "observed_at": self.parsed.observed_date,
                "expires_at": self.parsed.promo_expires_at or None,
            }
            for it in self.parsed.items
        ]
        count = db.upsert_prices_bulk(items_to_save)

        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

        store_label = STORE_LABELS[store]
        kind_label = "promotions" if source == "promo" else "prix ticket"
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else discord.Embed()
        embed.color = 0x2ECC71
        embed.title = f"✅ Enregistré — {count} {kind_label} ({store_label})"
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Enregistrer (E.Leclerc)", style=discord.ButtonStyle.success, emoji="✅")
    async def save_leclerc(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._save_for_store(interaction, "leclerc")

    @discord.ui.button(label="Enregistrer (Monoprix)", style=discord.ButtonStyle.primary, emoji="✅")
    async def save_monoprix(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._save_for_store(interaction, "monoprix")

    @discord.ui.button(label="Corriger un prix", style=discord.ButtonStyle.secondary, emoji="✏️")
    async def edit_item_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.parsed.items:
            await interaction.response.send_message(
                "Aucun article à corriger.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "Quel article veux-tu corriger (ou retirer avec prix `0`) ?",
            view=EditReceiptSelectView(self),
            ephemeral=True,
        )

    @discord.ui.button(label="Annuler", style=discord.ButtonStyle.danger, emoji="❌")
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else discord.Embed()
        embed.color = 0x95A5A6
        embed.title = "❌ Import annulé (aucun prix enregistré)"
        await interaction.response.edit_message(embed=embed, view=self)


# =====================================================================
# Logique de génération et envoi du planning
# =====================================================================

async def generate_and_send_plan(
    channel: discord.abc.Messageable,
    user_inventory_text: str,
    store_override: Optional[str] = None,
    channel_id: Optional[str] = None,
) -> WeeklyPlan:
    cid = str(channel_id) if channel_id is not None else str(getattr(channel, "id", "default"))
    int_cid = int(cid) if cid.isdigit() else 0
    db = get_db()
    if int_cid:
        db.ensure_channel_initialized(cid, preset=_channel_preset(int_cid))

    loop = asyncio.get_running_loop()
    planner = MealPlanner(db=db, channel_id=cid)
    plan = await loop.run_in_executor(
        None,
        lambda: planner.build_plan(user_inventory_text, store_override=store_override),
    )

    await channel.send(embed=create_intro_embed(plan))

    day_messages: Dict[str, discord.Message] = {}
    days_order = [
        ("Lundi soir", "Mardi midi"),
        ("Mardi soir", "Mercredi midi"),
        ("Mercredi soir", "Jeudi midi"),
        ("Jeudi soir", "Vendredi midi"),
    ]
    for dinner_day, lunch_day in days_order:
        emb = create_daily_embed_for_pair(plan, dinner_day, lunch_day)
        if emb is not None:
            msg = await channel.send(embed=emb)
            day_messages[dinner_day] = msg

    view = PlanActionView(plan=plan, day_messages=day_messages, channel_id=cid)
    shopping_msg = await channel.send(embed=create_shopping_embed(plan), view=view)
    view.shopping_message = shopping_msg
    return plan


# =====================================================================
# Tâches planifiées 24/7
# =====================================================================

@tasks.loop(time=dt_time(hour=19, minute=0, tzinfo=PARIS_TZ))
async def sunday_reminder_loop() -> None:
    now = datetime.now(PARIS_TZ)
    if now.weekday() != 6:  # 6 = dimanche
        return
    if not ALLOWED_CHANNEL_IDS:
        return

    db = get_db()
    for cid in sorted(ALLOWED_CHANNEL_IDS):
        profile = db.get_profile(channel_id=str(cid))
        if profile.get("weekly_reminder_enabled", "true").lower() != "true":
            continue

        channel = bot.get_channel(cid)
        if channel is None:
            try:
                channel = await bot.fetch_channel(cid)
            except Exception as exc:
                logger.warning("Rappel dominical impossible sur %s : %s", cid, exc)
                continue

        if profile.get("meal_mode") == "dinner_only":
            desc = (
                "Qu'est-ce que tu as déjà / ce que tu veux manger cette semaine ?\n"
                "Précise-le aussi si tu as besoin d'un ou plusieurs **midis** cette semaine — "
                "sinon je planifie tes dîners du lundi soir au jeudi soir."
            )
        else:
            desc = (
                "Qu'est-ce que tu ramènes du week-end (plats déjà prêts, légumes, viande...) ?\n"
                "Réponds directement à ce message ou utilise `/planning` — "
                "je prépare tes repas équilibrés (Tupperware ×2) et compare **E.Leclerc vs Monoprix**."
            )

        embed = discord.Embed(
            title="📅 Check-in de la semaine !",
            description=desc,
            color=0x3498DB,
        )
        msg = await channel.send(embed=embed)
        _last_reminder_message_ids[cid] = msg.id
        logger.info("Rappel dominical envoyé sur %s (message ID %s).", cid, msg.id)


@sunday_reminder_loop.before_loop
async def _before_sunday_reminder() -> None:
    await bot.wait_until_ready()


@tasks.loop(hours=168)
async def open_prices_sync_loop() -> None:
    loop = asyncio.get_running_loop()
    try:
        summary = await loop.run_in_executor(None, get_open_prices_client().sync_all_stores, get_db())
        logger.info("Synchro hebdo Open Prices terminée : %s", summary)
    except Exception as exc:
        logger.warning("Erreur synchro hebdo Open Prices : %s", exc)


@open_prices_sync_loop.before_loop
async def _before_open_prices_sync() -> None:
    await bot.wait_until_ready()


# =====================================================================
# Événements Discord
# =====================================================================

@bot.event
async def on_ready() -> None:
    logger.info("Bot connecté en tant que %s (ID: %s)", bot.user.name, bot.user.id)

    # Synchro immédiate des Slash commands sur chaque serveur des salons configurés
    try:
        synced_guilds: Set[int] = set()
        for cid in sorted(ALLOWED_CHANNEL_IDS):
            channel = bot.get_channel(cid) or await bot.fetch_channel(cid)
            guild = getattr(channel, "guild", None)
            if guild is not None and guild.id not in synced_guilds:
                bot.tree.copy_global_to(guild=guild)
                synced = await bot.tree.sync(guild=guild)
                synced_guilds.add(guild.id)
                logger.info("%d commandes Slash synchronisées sur le serveur '%s'.", len(synced), guild.name)
        if not synced_guilds:
            synced = await bot.tree.sync()
            logger.info("%d commandes Slash synchronisées globalement.", len(synced))
    except Exception as exc:
        logger.warning("Échec de synchronisation des commandes Slash : %s", exc)

    if not sunday_reminder_loop.is_running():
        sunday_reminder_loop.start()
    if not open_prices_sync_loop.is_running():
        open_prices_sync_loop.start()

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="Leclerc & Monoprix 🛒 | /planning",
        )
    )


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return
    if not _is_allowed_channel(message.channel.id):
        return

    # 1. Photo ou PDF de ticket de caisse ou prospectus promo
    supported_attachments = [
        att for att in message.attachments
        if (att.content_type or "").startswith("image/")
        or (att.content_type or "").split(";")[0].strip().lower() == "application/pdf"
        or att.filename.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".pdf"))
    ]
    if supported_attachments:
        att = supported_attachments[0]
        if att.size > 20 * 1024 * 1024:
            await message.channel.send("⚠️ Fichier trop volumineux (limite : 20 Mo).")
            return
        async with message.channel.typing():
            try:
                file_bytes = await att.read()
                raw_ct = (att.content_type or "").split(";")[0].strip().lower()
                if att.filename.lower().endswith(".pdf") or raw_ct == "application/pdf":
                    mime_type = "application/pdf"
                else:
                    mime_type = raw_ct or "image/jpeg"
                loop = asyncio.get_running_loop()
                parsed = await loop.run_in_executor(
                    None,
                    get_vision_parser().parse_image,
                    file_bytes,
                    mime_type,
                    message.content.strip(),
                )
                if parsed.doc_type == "other" or not parsed.items:
                    await message.channel.send(
                        "📄 Je n'ai détecté aucun prix alimentaire exploitable dans ce fichier. "
                        "Envoie une photo nette ou un PDF d'e-ticket / prospectus promo."
                    )
                    return
                view = ReceiptConfirmView(parsed)
                preview_msg = await message.channel.send(
                    embed=create_receipt_preview_embed(parsed),
                    view=view,
                )
                view.preview_message = preview_msg
            except Exception as exc:
                logger.exception("Erreur d'analyse de fichier : %s", exc)
                await message.channel.send(
                    f"⚠️ Impossible d'analyser le fichier : `{exc}`"
                )
        return

    content_strip = message.content.strip()
    content_lower = content_strip.lower()

    is_planning_cmd = content_strip.startswith("!planning")
    reminder_id = _last_reminder_message_ids.get(message.channel.id)
    is_reply_to_reminder = (
        message.reference is not None
        and reminder_id is not None
        and message.reference.message_id == reminder_id
    )
    is_freeform = (
        not content_strip.startswith("!")
        and any(content_lower.startswith(t) for t in _FREEFORM_TRIGGERS)
    )

    if is_planning_cmd or is_reply_to_reminder or is_freeform:
        raw_text = content_strip[len("!planning"):].strip() if is_planning_cmd else content_strip
        if not raw_text:
            await message.channel.send(
                "Indique ce que tu ramènes du week-end (ex. `!planning 1 part de quiche, des courgettes`) ou utilise `/planning`."
            )
            return
        async with message.channel.typing():
            try:
                await generate_and_send_plan(
                    message.channel,
                    raw_text,
                    channel_id=str(message.channel.id),
                )
            except Exception as exc:
                logger.exception("Erreur génération planning : %s", exc)
                await message.channel.send(f"⚠️ Erreur lors de la génération du planning : `{exc}`")
        return

    await bot.process_commands(message)


@bot.command(name="aide")
async def cmd_aide_prefix(ctx: commands.Context) -> None:
    if not _is_allowed_channel(ctx.channel.id):
        return
    await ctx.send(embed=_build_help_embed())


def _build_help_embed() -> discord.Embed:
    return discord.Embed(
        title="📖 Guide MealOps V2 (Leclerc & Monoprix)",
        description=(
            "**Utilisation rapide :**\n"
            "• Écris directement tes restes (ex. `Ce week-end j'ai : 1 quiche, des courgettes`)\n"
            "• **Dépose une photo ou un PDF** (e-ticket, prospectus promo) pour enregistrer tes vrais prix\n\n"
            "**Commandes Slash :**\n"
            "• `/planning <inventaire> [magasin]` — Génère le planning équilibré + comparateur Leclerc/Monoprix\n"
            "• `/placard voir|ajouter|retirer` — Gère ton placard permanent\n"
            "• `/profil voir|definir` — Matériel, temps max, budget, bannis, villes des magasins, rappel dimanche\n"
            "• `/prix chercher|ajouter|supprimer|synchro|stats` — Consulte, corrige ou synchronise ta base de prix (Open Prices)\n"
            "• `/historique` — Tes derniers repas validés et tes favoris\n"
        ),
        color=0x3498DB,
    )


# =====================================================================
# Slash Commands
# =====================================================================

@bot.tree.command(name="aide", description="Affiche le guide complet de MealOps V2")
async def slash_aide(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.send_message(embed=_build_help_embed(), ephemeral=True)


@bot.tree.command(name="planning", description="Génère ton planning équilibré et compare E.Leclerc vs Monoprix")
@app_commands.describe(
    inventaire="Ce que tu ramènes / ce qu'il te reste (ex: 1 part de quiche, 4 œufs)",
    magasin="Magasin souhaité (auto = recommande le moins cher)",
)
async def slash_planning(
    interaction: discord.Interaction,
    inventaire: str,
    magasin: Literal["auto", "leclerc", "monoprix"] = "auto",
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.send_message("⏳ Génération du planning en cours...", ephemeral=True)
    store_override = None if magasin == "auto" else magasin
    try:
        await generate_and_send_plan(
            interaction.channel,
            inventaire,
            store_override=store_override,
            channel_id=str(interaction.channel_id),
        )
    except Exception as exc:
        logger.exception("Erreur /planning : %s", exc)
        await interaction.followup.send(f"⚠️ Erreur lors de la génération : `{exc}`", ephemeral=True)


# --- Groupe /placard ---
placard_group = app_commands.Group(name="placard", description="Gère ton placard permanent")


@placard_group.command(name="voir", description="Affiche les produits de ton placard permanent")
async def placard_voir(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    items = get_db().get_pantry(channel_id=str(interaction.channel_id))
    if not items:
        await interaction.response.send_message("Ton placard est vide.", ephemeral=True)
        return
    by_cat: Dict[str, List[str]] = {}
    for it in items:
        by_cat.setdefault(it["category"], []).append(f"• {it['display_name']}")
    embed = discord.Embed(title="🌾 Placard permanent", color=0x2ECC71)
    for cat, lines in by_cat.items():
        embed.add_field(name=cat, value="\n".join(lines)[:1024], inline=False)
    await interaction.response.send_message(embed=embed)


@placard_group.command(name="ajouter", description="Ajoute un article permanent au placard")
async def placard_ajouter(
    interaction: discord.Interaction,
    nom: str,
    categorie: str = "Placard",
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    get_db().add_pantry_item(nom, categorie, channel_id=str(interaction.channel_id))
    await interaction.response.send_message(f"✅ **{nom}** ajouté au placard (*{categorie}*).")


@placard_group.command(name="retirer", description="Retire un article du placard permanent")
async def placard_retirer(interaction: discord.Interaction, nom: str) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    removed = get_db().remove_pantry_item(nom, channel_id=str(interaction.channel_id))
    if removed:
        await interaction.response.send_message(f"🗑️ **{nom}** retiré du placard.")
    else:
        await interaction.response.send_message(f"Aucun article trouvé pour **{nom}**.", ephemeral=True)


bot.tree.add_command(placard_group)


# --- Groupe /profil ---
profil_group = app_commands.Group(name="profil", description="Configure ton profil culinaire et tes magasins")


@profil_group.command(name="voir", description="Affiche ton profil actuel")
async def profil_voir(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    p = get_db().get_profile(channel_id=str(interaction.channel_id))
    owner = p.get("owner_name") or "MealOps"
    mode_lbl = "Dîners uniquement (lun-jeu)" if p.get("meal_mode") == "dinner_only" else "Tupperware ×2 (lun-ven midi)"
    embed = discord.Embed(title=f"👤 Profil MealOps — {owner}", color=0x9B59B6)
    embed.add_field(name="📅 Mode repas", value=mode_lbl, inline=True)
    embed.add_field(name="⏱️ Temps max", value=f"{p.get('max_prep_min', '15')} min", inline=True)
    embed.add_field(name="💶 Budget max / portion", value=f"{p.get('max_cost_per_portion', '4.0')} €", inline=True)
    embed.add_field(name="🍳 Matériel", value=p.get("equipment") or "—", inline=False)
    embed.add_field(name="🥗 Objectifs nutritionnels", value=p.get("dietary_goals") or "Aucun", inline=False)
    embed.add_field(name="🚫 Aliments bannis / allergies", value=p.get("dislikes") or "Aucun", inline=False)
    embed.add_field(name="❤️ Préférences", value=p.get("preferences") or "Aucune", inline=False)
    embed.add_field(name="🏪 Magasin par défaut", value=p.get("default_store", "auto"), inline=True)
    embed.add_field(
        name="📋 Google Tasks",
        value="Activé" if p.get("google_tasks_enabled", "false").lower() == "true" else "Désactivé",
        inline=True,
    )
    embed.add_field(
        name="📅 Rappel dimanche 19h",
        value="Activé" if p.get("weekly_reminder_enabled", "true") == "true" else "Désactivé",
        inline=True,
    )
    embed.add_field(
        name="📍 Magasins Open Prices",
        value=(
            f"• **E.Leclerc** : {p.get('leclerc_city') or 'non définie'} "
            f"(ID: `{p.get('leclerc_location_id') or '—'}`)\n"
            f"• **Monoprix** : {p.get('monoprix_city') or 'non définie'} "
            f"(ID: `{p.get('monoprix_location_id') or '—'}`)"
        ),
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@profil_group.command(name="definir", description="Modifie un ou plusieurs champs de ton profil")
@app_commands.describe(
    materiel="Ex: 1 poêle, 1 casserole, micro-ondes, four, airfryer",
    temps_max="Temps de préparation maximum en minutes",
    budget_max="Budget maximum par portion en euros",
    bannis="Aliments bannis ou allergies séparés par des virgules",
    preferences="Goûts / préférences culinaires",
    objectifs_nutrition="Contraintes/objectifs (ex: limiter gluten, riche en fer, déficit calorique)",
    mode_repas="tupperware_x2 (lun-ven midi) ou dinner_only (lun-jeu soir uniquement)",
    ville_leclerc="Ville de ton E.Leclerc (pour Open Prices)",
    ville_monoprix="Ville de ton Monoprix (pour Open Prices)",
    magasin_defaut="auto, leclerc ou monoprix",
    google_tasks="Activer la synchro Google Tasks sur ce salon",
    rappel_dimanche="Activer le rappel automatique du dimanche 19h",
)
async def profil_definir(
    interaction: discord.Interaction,
    materiel: Optional[str] = None,
    temps_max: Optional[int] = None,
    budget_max: Optional[float] = None,
    bannis: Optional[str] = None,
    preferences: Optional[str] = None,
    objectifs_nutrition: Optional[str] = None,
    mode_repas: Optional[Literal["tupperware_x2", "dinner_only"]] = None,
    ville_leclerc: Optional[str] = None,
    ville_monoprix: Optional[str] = None,
    magasin_defaut: Optional[Literal["auto", "leclerc", "monoprix"]] = None,
    google_tasks: Optional[bool] = None,
    rappel_dimanche: Optional[bool] = None,
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    cid = str(interaction.channel_id)
    db = get_db()
    updated: List[str] = []
    if materiel is not None:
        db.set_profile_field("equipment", materiel, channel_id=cid)
        updated.append("matériel")
    if temps_max is not None and temps_max > 0:
        db.set_profile_field("max_prep_min", str(temps_max), channel_id=cid)
        updated.append("temps_max")
    if budget_max is not None and budget_max > 0:
        db.set_profile_field("max_cost_per_portion", f"{budget_max:.2f}", channel_id=cid)
        updated.append("budget_max")
    if bannis is not None:
        db.set_profile_field("dislikes", bannis, channel_id=cid)
        updated.append("bannis")
    if preferences is not None:
        db.set_profile_field("preferences", preferences, channel_id=cid)
        updated.append("préférences")
    if objectifs_nutrition is not None:
        db.set_profile_field("dietary_goals", objectifs_nutrition, channel_id=cid)
        updated.append("objectifs_nutrition")
    if mode_repas is not None:
        db.set_profile_field("meal_mode", mode_repas, channel_id=cid)
        updated.append("mode_repas")
    if ville_leclerc is not None:
        db.set_profile_field("leclerc_city", ville_leclerc, channel_id=cid)
        db.set_profile_field("leclerc_location_id", "", channel_id=cid)
        updated.append("ville_leclerc")
    if ville_monoprix is not None:
        db.set_profile_field("monoprix_city", ville_monoprix, channel_id=cid)
        db.set_profile_field("monoprix_location_id", "", channel_id=cid)
        updated.append("ville_monoprix")
    if magasin_defaut is not None:
        db.set_profile_field("default_store", magasin_defaut, channel_id=cid)
        updated.append("magasin_defaut")
    if google_tasks is not None:
        db.set_profile_field("google_tasks_enabled", "true" if google_tasks else "false", channel_id=cid)
        updated.append("google_tasks")
    if rappel_dimanche is not None:
        db.set_profile_field("weekly_reminder_enabled", "true" if rappel_dimanche else "false", channel_id=cid)
        updated.append("rappel_dimanche")

    if not updated:
        await interaction.response.send_message("Aucun champ modifié.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"✅ Profil mis à jour : **{', '.join(updated)}**."
    )


bot.tree.add_command(profil_group)


# --- Groupe /prix ---
prix_group = app_commands.Group(name="prix", description="Consulte, ajoute et synchronise les prix Leclerc/Monoprix")


@prix_group.command(name="chercher", description="Recherche un produit dans la base de prix locale")
async def prix_chercher(interaction: discord.Interaction, produit: str) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    matches = get_db().search_prices(produit)
    if not matches:
        await interaction.response.send_message(
            f"Aucun prix enregistré pour **{produit}**. Envoie une photo de ticket ou lance `/prix synchro`.",
            ephemeral=True,
        )
        return
    lines = []
    for m in matches[:25]:
        store_lbl = STORE_LABELS.get(m["store"], m["store"])
        badge = _format_source_badge(m["source"], m.get("promo_details", ""))
        qty = f" ({m['unit_quantity']})" if m.get("unit_quantity") else ""
        lines.append(f"• **[{store_lbl}]** {m['display_name']}{qty} : **{m['price']:.2f} €** [{badge}] — `{m['observed_at']}`")

    embed = discord.Embed(title=f"🔎 Résultats pour « {produit} »", color=0x3498DB)
    for i, chunk in enumerate(_chunk_lines(lines)):
        embed.add_field(name="Prix trouvés" if i == 0 else "Suite", value=chunk, inline=False)
    await interaction.response.send_message(embed=embed)


@prix_group.command(name="ajouter", description="Ajoute ou met à jour manuellement un prix en base")
async def prix_ajouter(
    interaction: discord.Interaction,
    magasin: Literal["leclerc", "monoprix"],
    produit: str,
    prix: float,
    quantite: str = "",
    rayon: str = "Épicerie salée",
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    if prix <= 0:
        await interaction.response.send_message("Le prix doit être supérieur à 0 €.", ephemeral=True)
        return
    get_db().upsert_price(
        display_name=produit,
        store=magasin,
        price=prix,
        source="ticket",
        unit_quantity=quantite,
        department=rayon,
    )
    await interaction.response.send_message(
        f"✅ Prix enregistré : **[{STORE_LABELS[magasin]}]** {produit} = **{prix:.2f} €** [🧾 Ticket]"
    )


@prix_group.command(name="supprimer", description="Supprime un produit de la base de prix locale")
@app_commands.describe(
    produit="Nom exact (ou mot-clé unique) du produit à supprimer",
    magasin="Limiter la suppression à un seul magasin (optionnel)",
)
async def prix_supprimer(
    interaction: discord.Interaction,
    produit: str,
    magasin: Optional[Literal["leclerc", "monoprix"]] = None,
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    deleted = get_db().delete_price(produit, store=magasin)
    if deleted > 0:
        scope = f" chez **{STORE_LABELS[magasin]}**" if magasin else ""
        await interaction.response.send_message(
            f"🗑️ **{deleted} entrée(s)** supprimée(s) pour **{produit}**{scope}."
        )
    else:
        await interaction.response.send_message(
            f"Aucune correspondance exacte ou unique trouvée pour **{produit}**. "
            "Utilise `/prix chercher` pour copier le nom exact.",
            ephemeral=True,
        )


@prix_group.command(name="synchro", description="Synchronise maintenant les prix Open Prices (E.Leclerc & Monoprix)")
async def prix_synchro(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.defer(thinking=True)
    loop = asyncio.get_running_loop()
    summary = await loop.run_in_executor(None, get_open_prices_client().sync_all_stores, get_db())

    embed = discord.Embed(title="🌐 Synchronisation Open Prices terminée", color=0x2ECC71 if not summary["errors"] else 0xF39C12)
    embed.add_field(
        name="E.Leclerc",
        value=f"**{summary['synced'].get('leclerc', 0)}** prix synchronisés"
        + (f"\n📍 {summary['locations']['leclerc'].get('osm_name', '')}" if "leclerc" in summary["locations"] else ""),
        inline=True,
    )
    embed.add_field(
        name="Monoprix",
        value=f"**{summary['synced'].get('monoprix', 0)}** prix synchronisés"
        + (f"\n📍 {summary['locations']['monoprix'].get('osm_name', '')}" if "monoprix" in summary["locations"] else ""),
        inline=True,
    )
    if summary.get("purged_promos"):
        embed.add_field(name="Promos expirées purgées", value=str(summary["purged_promos"]), inline=False)
    if summary["errors"]:
        embed.add_field(name="⚠️ Erreurs", value="\n".join(summary["errors"])[:1024], inline=False)
    await interaction.followup.send(embed=embed)


@prix_group.command(name="stats", description="Affiche les statistiques de ta base de prix SQLite")
async def prix_stats(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    stats = get_db().get_price_stats()
    embed = discord.Embed(title=f"📊 Base de prix ({stats['total']} entrées actives)", color=0x3498DB)
    for store in VALID_STORES:
        s = stats["by_store"][store]
        embed.add_field(
            name=STORE_LABELS[store],
            value=(
                f"Total : **{s['total']}**\n"
                f"🧾 Ticket : {s['ticket']} | 🏷️ Promo : {s['promo']} | 🌐 Open Prices : {s['open_prices']}"
            ),
            inline=True,
        )
    await interaction.response.send_message(embed=embed)


bot.tree.add_command(prix_group)


# --- /historique ---
@bot.tree.command(name="historique", description="Affiche tes derniers repas validés et tes favoris")
async def slash_historique(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    cid = str(interaction.channel_id)
    db = get_db()
    recent = db.get_recent_meals(days=60, limit=10, channel_id=cid)
    favs = db.get_favorite_meals(limit=10, channel_id=cid)

    embed = discord.Embed(title="📜 Historique & Favoris", color=0xE67E22)
    recent_lines = [
        f"• {'⭐ ' if m['is_favorite'] else ''}{m['dish_title']} *({m['cooked_date']})*"
        for m in recent
    ]
    embed.add_field(
        name="10 derniers repas validés",
        value="\n".join(recent_lines)[:1024] if recent_lines else "Aucun repas validé pour l'instant.",
        inline=False,
    )
    fav_lines = [f"• ⭐ {m['dish_title']}" for m in favs]
    embed.add_field(
        name="Favoris",
        value="\n".join(fav_lines)[:1024] if fav_lines else "Aucun favori enregistré.",
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


def main() -> None:
    if not DISCORD_TOKEN or not DISCORD_TOKEN.strip():
        logger.error("DISCORD_TOKEN absent du fichier .env.")
        sys.exit(1)

    # Initialise SQLite dès le démarrage
    db = get_db()
    logger.info("Base SQLite prête : %s", db.db_path)

    if not DISCORD_CHANNEL_ID:
        logger.warning("DISCORD_CHANNEL_ID non défini : le bot écoutera sans restriction de salon.")

    try:
        bot.run(DISCORD_TOKEN)
    except discord.LoginFailure:
        logger.critical("Échec de connexion : DISCORD_TOKEN invalide.")
        sys.exit(1)
    except Exception as exc:
        logger.critical("Erreur fatale : %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
