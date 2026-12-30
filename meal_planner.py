"""Moteur de planification des repas V2 (SQLite + Gemini 2.5 Flash + comparateur Leclerc/Monoprix).

Fonctionnalités V2 :
1. Zéro faux catalogue : s'appuie uniquement sur la base SQLite locale (ticket, promo, open_prices).
2. Comparateur 1 magasin par course : calcule le panier estimé E.Leclerc vs Monoprix.
3. Mémoire SQLite injectée dans Gemini : profil (matériel, bannis, goûts, temps max),
   placard réel configurable, historique récent (anti-répétition) et favoris.
4. Équilibre alimentaire imposé : 1 protéine + 1 légume + 1 féculent par dîner cuisiné.
5. Règle Tupperware x2 (0 min de cuisine le midi) et plafond ≤ max_cost_per_portion (4 € par défaut).
6. Changement ciblé d'un seul jour (`swap_day`) sans tout régénérer.
7. Fallback local honnête (drapeau `used_fallback=True` + `fallback_reason`).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from database import RepasDB, STORE_LABELS, VALID_STORES, _tokenize, normalize_text

load_dotenv()

logger = logging.getLogger("meal_planner")
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False
    logger.warning("Package google-genai non disponible. Le moteur fonctionnera en mode local.")

MAX_COST_PER_PORTION_EUR = 4.0
BUDGET_TOLERANCE = 1.15

# Estimations réalistes de secours (uniquement si absent de SQLite ET non estimé par Gemini)
_DEPT_DEFAULT_PRICE: Dict[str, float] = {
    "Boucherie & Volaille": 4.20,
    "Poissonnerie": 4.80,
    "Fruits & Légumes": 2.20,
    "Crèmerie & Fromages": 2.50,
    "Épicerie salée": 1.90,
    "Surgelés": 3.00,
    "Autres": 2.50,
}


# =====================================================================
# Schémas Pydantic pour les sorties JSON structurées de Gemini
# =====================================================================

class MealSlotSchema(BaseModel):
    day: str = Field(description="Ex: 'Lundi soir', 'Mardi midi', etc.")
    meal_type: str = Field(description="'Dîner' ou 'Déjeuner'")
    dish_title: str = Field(description="Nom évocateur du plat")
    is_cooked: bool = Field(description="True si préparé le soir même, False si réchauffage/tupperware")
    tupperware_origin: Optional[str] = Field(default=None, description="Jour du dîner d'origine si tupperware")
    notes: str = Field(default="", description="Conseil rapide ou mention tupperware/réchauffage")
    prep_time_min: int = Field(default=10, description="Temps de préparation en minutes")
    utensils: str = Field(default="1 poêle", description="Ustensile(s) nécessaire(s)")
    balanced_summary: str = Field(
        default="",
        description="Dîner cuisiné uniquement : 'Protéine • Légume • Féculent' (ex: 'Poulet • Courgettes • Riz')",
    )
    recipe_ingredients: List[str] = Field(
        default_factory=list,
        description="Dîner cuisiné uniquement : ingrédients avec quantités pour 2 portions (ex: 'Filets de poulet — 250g')",
    )
    recipe_steps: List[str] = Field(
        default_factory=list,
        description="Dîner cuisiné uniquement : 4 à 7 étapes très concrètes pour un débutant",
    )
    cost_per_portion_eur: float = Field(
        default=0.0,
        description="Coût estimé d'UNE portion en euros (≤ budget max, soit 2x ce montant pour la double portion)",
    )
    estimated_kcal_per_portion: int = Field(
        default=0,
        description="Estimation kcal d'UNE portion si suivi calorique / déficit calorique demandé, sinon 0",
    )


class PlannedPreparationSchema(BaseModel):
    slot_name: str = Field(description="Ex: 'Préparation 1' ou 'Restes'")
    recipe_title: str = Field(description="Titre de la recette cuisinée")
    portions: int = Field(default=2, description="Toujours 2 portions pour le tupperware")
    dinner_day: str = Field(description="Jour du dîner")
    lunch_day: str = Field(description="Jour du déjeuner du lendemain")
    is_weekend_item: bool = Field(default=False)
    source_notes: str = Field(default="")
    prep_time_min: int = Field(default=10)
    utensils: str = Field(default="1 poêle")


class ShoppingItemSchema(BaseModel):
    name: str = Field(description="Nom simple du produit à acheter (JAMAIS un article déjà dans le placard)")
    department: str = Field(description="Rayon : Fruits & Légumes, Boucherie & Volaille, Poissonnerie, Crèmerie & Fromages, Épicerie salée, Surgelés, Autres")
    quantity: str = Field(description="Quantité requise pour les portions prévues")
    estimated_price: float = Field(default=2.5, description="Estimation réaliste en euros du produit à acheter (paquet ou poids indiqué)")


class GeminiPlanResponseSchema(BaseModel):
    start_day: str = Field(description="Premier créneau actif (ex: 'Lundi soir')")
    schedule: List[MealSlotSchema]
    preparations: List[PlannedPreparationSchema]
    shopping_list: List[ShoppingItemSchema]
    weekend_items_used: List[str] = Field(default_factory=list)
    pantry_staples_used: List[str] = Field(default_factory=list)


class GeminiSwapDaySchema(BaseModel):
    dinner: MealSlotSchema
    lunch: MealSlotSchema
    new_dish_ingredients: List[ShoppingItemSchema] = Field(
        default_factory=list,
        description="Ingrédients à acheter uniquement pour ce nouveau plat (hors placard et hors restes)",
    )
    pantry_staples_used: List[str] = Field(default_factory=list)


# =====================================================================
# Dataclasses internes
# =====================================================================

@dataclass
class Ingredient:
    name: str
    quantity: str = ""
    department: str = "Épicerie salée"
    keywords: List[str] = field(default_factory=list)
    estimated_price: float = 2.0
    is_pantry: bool = False


@dataclass
class Recipe:
    id: str
    title: str
    ingredients: List[Ingredient]
    instructions_brief: str
    steps: List[str] = field(default_factory=list)
    prep_time_min: int = 10
    utensils: str = "1 poêle"
    est_cost_per_portion: float = 3.0
    balanced_summary: str = ""
    contains_gluten: bool = False
    iron_rich: bool = False
    est_kcal: int = 500


def _format_ingredient(ing: Ingredient) -> str:
    name = ing.name.replace(" (placard)", "")
    return f"{name} — {ing.quantity}" if ing.quantity else name


@dataclass
class MealSlot:
    day: str
    meal_type: str
    dish_title: str
    is_cooked: bool
    tupperware_origin: Optional[str] = None
    notes: str = ""
    prep_time_min: int = 10
    utensils: str = ""
    balanced_summary: str = ""
    ingredients: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    cost_per_portion: float = 0.0
    estimated_kcal: int = 0
    portions: int = 2


@dataclass
class PlannedPreparation:
    slot_name: str
    recipe_title: str
    portions: int = 2
    dinner_day: str = ""
    lunch_day: str = ""
    is_weekend_item: bool = False
    source_notes: str = ""
    prep_time_min: int = 10
    utensils: str = ""


@dataclass
class ShoppingItem:
    name: str
    department: str
    quantity: str
    estimated_price: float = 2.5
    price_leclerc: float = 2.5
    source_leclerc: str = "estimated"  # "promo" | "ticket" | "open_prices" | "estimated"
    promo_leclerc: str = ""
    price_monoprix: float = 2.5
    source_monoprix: str = "estimated"
    promo_monoprix: str = ""

    def price_for(self, store: str) -> Tuple[float, str, str]:
        if store == "monoprix":
            return self.price_monoprix, self.source_monoprix, self.promo_monoprix
        return self.price_leclerc, self.source_leclerc, self.promo_leclerc


@dataclass
class StoreComparison:
    leclerc_total: float = 0.0
    leclerc_real_count: int = 0
    monoprix_total: float = 0.0
    monoprix_real_count: int = 0
    total_items: int = 0
    recommended_store: str = "leclerc"


@dataclass
class WeeklyPlan:
    schedule: List[MealSlot]
    preparations: List[PlannedPreparation]
    shopping_list: List[ShoppingItem]
    weekend_items_used: List[str]
    pantry_staples_used: List[str] = field(default_factory=list)
    start_day: str = "Lundi soir"
    selected_store: str = "leclerc"
    forced_store: Optional[str] = None
    comparison: StoreComparison = field(default_factory=StoreComparison)
    used_fallback: bool = False
    fallback_reason: str = ""
    total_estimated_price: float = 0.0

    def sync_total_for_store(self, store: Optional[str] = None) -> None:
        target = store or self.selected_store
        if target not in VALID_STORES:
            target = "leclerc"
        self.selected_store = target
        self.total_estimated_price = (
            self.comparison.monoprix_total if target == "monoprix" else self.comparison.leclerc_total
        )


# Catalogue équilibré de secours (1 protéine + 1 légume + 1 féculent par recette, ≤ 4 €/portion)
RECIPE_CATALOG: List[Recipe] = [
    Recipe(
        id="poulet_curry_courgettes_riz",
        title="Poêlée express de poulet au curry & courgettes (sur riz)",
        ingredients=[
            Ingredient("Filets de poulet", "250g", "Boucherie & Volaille", ["poulet", "filet", "escalope"], 3.50),
            Ingredient("Courgettes", "2 pièces", "Fruits & Légumes", ["courgette", "courgettes"], 1.40),
            Ingredient("Crème fraîche", "10cl", "Crèmerie & Fromages", ["creme", "creme fraiche"], 1.10),
            Ingredient("Riz basmati (placard)", "150g", "Épicerie salée", ["riz", "basmati"], 0.0, is_pantry=True),
        ],
        instructions_brief="Dorer le poulet émincé avec les courgettes, lier crème et curry, servir sur le riz.",
        steps=[
            "Fais bouillir 300 ml d'eau salée, ajoute le riz et cuis 10 min à feu moyen couvert.",
            "Coupe le poulet en petits dés et les courgettes en petits morceaux.",
            "Dans une poêle chaude huilée, fais dorer le poulet 5 min à feu vif.",
            "Ajoute les courgettes et cuis 4 min en remuant.",
            "Baisse le feu, ajoute la crème, 1 c. à café de curry, sel et poivre, mélange 2 min.",
            "Sers sur le riz et mets la moitié en tupperware pour demain midi.",
        ],
        prep_time_min=10,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=3.0,
        balanced_summary="Poulet • Courgettes • Riz",
        contains_gluten=False,
        iron_rich=False,
        est_kcal=490,
    ),
    Recipe(
        id="penne_hache_tomates",
        title="Penne façon bolognese express aux tomates & bœuf haché",
        ingredients=[
            Ingredient("Steaks hachés pur bœuf", "2 pièces (200g)", "Boucherie & Volaille", ["boeuf", "steak", "hache"], 3.20),
            Ingredient("Coulis de tomates", "250g", "Épicerie salée", ["coulis", "tomate"], 1.20),
            Ingredient("Carottes râpées ou en dés", "150g", "Fruits & Légumes", ["carotte", "carottes"], 0.90),
            Ingredient("Pâtes penne (placard)", "200g", "Épicerie salée", ["penne", "pate", "pates"], 0.0, is_pantry=True),
        ],
        instructions_brief="Émietter le bœuf haché avec la carotte, verser le coulis chaud et mélanger aux penne.",
        steps=[
            "Fais bouillir 1,5 L d'eau salée et cuis les penne 10 min.",
            "Émiette les steaks hachés dans une poêle chaude huilée et cuis 4 min.",
            "Ajoute les carottes coupées finement et cuis 3 min.",
            "Verse le coulis de tomates, sale, poivre, laisse mijoter 5 min à feu doux.",
            "Égoutte les pâtes, mélange avec la sauce et garde la moitié en tupperware.",
        ],
        prep_time_min=12,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=2.65,
        balanced_summary="Bœuf haché • Carottes • Pâtes",
        contains_gluten=True,
        iron_rich=True,
        est_kcal=560,
    ),
    Recipe(
        id="dahl_lentilles_epinards_riz",
        title="Dahl express de lentilles corail, épinards & lait de coco (sur riz)",
        ingredients=[
            Ingredient("Lentilles corail", "150g", "Épicerie salée", ["lentille", "lentilles"], 1.10),
            Ingredient("Épinards frais ou surgelés", "200g", "Fruits & Légumes", ["epinard", "epinards"], 1.50),
            Ingredient("Lait de coco", "20cl", "Épicerie salée", ["coco", "lait de coco"], 1.40),
            Ingredient("Riz basmati (placard)", "150g", "Épicerie salée", ["riz", "basmati"], 0.0, is_pantry=True),
        ],
        instructions_brief="Cuire les lentilles dans le lait de coco avec épinards et curry, servir sur riz.",
        steps=[
            "Fais bouillir 300 ml d'eau salée et cuis le riz 10 min à couvert.",
            "Rince les lentilles corail sous l'eau froide.",
            "Dans une casserole, mets les lentilles, le lait de coco, 20 cl d'eau et 1 c. à café de curry.",
            "Fais mijoter 10 min à feu doux en remuant régulièrement.",
            "Ajoute les épinards 2 min avant la fin, sale et poivre. Sers sur le riz.",
        ],
        prep_time_min=12,
        utensils="1 casserole",
        est_cost_per_portion=2.0,
        balanced_summary="Lentilles corail • Épinards • Riz",
        contains_gluten=False,
        iron_rich=True,
        est_kcal=480,
    ),
    Recipe(
        id="fajita_bowl_poulet_poivrons",
        title="Fajita-bowl rapide de poulet sauté & poivrons (sur riz)",
        ingredients=[
            Ingredient("Filets de poulet", "250g", "Boucherie & Volaille", ["poulet", "filet"], 3.50),
            Ingredient("Poivrons tricolores", "2 pièces", "Fruits & Légumes", ["poivron", "poivrons"], 1.90),
            Ingredient("Coulis de tomates", "100g", "Épicerie salée", ["coulis", "tomate"], 0.80),
            Ingredient("Riz basmati (placard)", "150g", "Épicerie salée", ["riz", "basmati"], 0.0, is_pantry=True),
        ],
        instructions_brief="Saisir poulet et poivrons en lamelles, lier avec 2 c. à soupe de coulis, servir sur riz.",
        steps=[
            "Fais cuire le riz 10 min dans 300 ml d'eau bouillante salée.",
            "Coupe le poulet et les poivrons en fines lamelles.",
            "Saisis le poulet 4 min à feu vif dans une poêle huilée.",
            "Ajoute les poivrons et poursuis 4 min.",
            "Verse 2 c. à soupe de coulis, paprika, sel et poivre, mélange 2 min.",
            "Sers sur le riz et réserve la moitié en tupperware.",
        ],
        prep_time_min=12,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=3.1,
        balanced_summary="Poulet • Poivrons • Riz",
        contains_gluten=False,
        iron_rich=False,
        est_kcal=470,
    ),
    Recipe(
        id="poelee_oeufs_champignons_pates",
        title="Poêlée champignons dorés, œufs & penne",
        ingredients=[
            Ingredient("Œufs plein air", "4 pièces", "Crèmerie & Fromages", ["oeuf", "oeufs"], 1.50),
            Ingredient("Champignons de Paris", "250g", "Fruits & Légumes", ["champignon", "champignons"], 1.80),
            Ingredient("Pâtes penne (placard)", "180g", "Épicerie salée", ["penne", "pate", "pates"], 0.0, is_pantry=True),
        ],
        instructions_brief="Faire dorer les champignons, ajouter les œufs et accompagner de pâtes.",
        steps=[
            "Cuis les penne 10 min dans l'eau bouillante salée.",
            "Émince les champignons et fais-les dorer 5 min à feu vif dans une poêle huilée.",
            "Sale, poivre, puis casse les 4 œufs dans la poêle et cuis 3 à 4 min jusqu'à ce qu'ils soient bien pris.",
            "Égoutte les pâtes et sers avec la poêlée (réserve la moitié pour le tupperware).",
        ],
        prep_time_min=10,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=1.65,
        balanced_summary="Œufs • Champignons • Pâtes",
        contains_gluten=True,
        iron_rich=True,
        est_kcal=510,
    ),
    Recipe(
        id="thon_tomate_courgettes_penne",
        title="Penne express au thon, courgettes & sauce tomate",
        ingredients=[
            Ingredient("Thon au naturel (boîte)", "160g", "Épicerie salée", ["thon", "poisson"], 2.10),
            Ingredient("Courgettes", "1 pièce", "Fruits & Légumes", ["courgette", "courgettes"], 0.90),
            Ingredient("Coulis de tomates", "200g", "Épicerie salée", ["coulis", "tomate"], 1.10),
            Ingredient("Pâtes penne (placard)", "200g", "Épicerie salée", ["penne", "pate", "pates"], 0.0, is_pantry=True),
        ],
        instructions_brief="Revenir les courgettes en dés, ajouter thon égoutté et coulis chaud sur les pâtes.",
        steps=[
            "Cuis les penne 10 min dans l'eau bouillante salée.",
            "Coupe la courgette en petits dés et fais-la revenir 5 min à la poêle avec un filet d'huile.",
            "Ajoute le thon égoutté et le coulis de tomates, sale, poivre et chauffe 3 min.",
            "Mélange aux pâtes égouttées et garde la moitié en tupperware.",
        ],
        prep_time_min=10,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=2.05,
        balanced_summary="Thon • Courgettes • Pâtes",
        contains_gluten=True,
        iron_rich=False,
        est_kcal=520,
    ),
    Recipe(
        id="omelette_courgettes_mozzarella_pates",
        title="Omelette moelleuse courgettes & mozzarella (sur pâtes)",
        ingredients=[
            Ingredient("Œufs plein air", "4 pièces", "Crèmerie & Fromages", ["oeuf", "oeufs"], 1.50),
            Ingredient("Courgettes", "1 pièce", "Fruits & Légumes", ["courgette", "courgettes"], 0.90),
            Ingredient("Mozzarella", "1 boule (125g)", "Crèmerie & Fromages", ["mozzarella", "fromage"], 1.80),
            Ingredient("Pâtes penne (placard)", "160g", "Épicerie salée", ["penne", "pate", "pates"], 0.0, is_pantry=True),
        ],
        instructions_brief="Revenir la courgette râpée, verser les œufs battus et la mozzarella en dés.",
        steps=[
            "Cuis les penne 10 min dans l'eau bouillante salée.",
            "Coupe la courgette en petits dés (ou râpe-la) et fais-la revenir 3 min dans une poêle huilée.",
            "Bats les œufs avec sel et poivre, verse dans la poêle et ajoute les cubes de mozzarella.",
            "Cuis 4 min à feu doux jusqu'à ce que l'omelette soit prise.",
            "Sers avec les pâtes et garde la moitié en tupperware.",
        ],
        prep_time_min=10,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=2.1,
        balanced_summary="Œufs & Mozzarella • Courgettes • Pâtes",
        contains_gluten=True,
        iron_rich=False,
        est_kcal=540,
    ),
    Recipe(
        id="pois_chiches_tomate_riz",
        title="Poêlée méditerranéenne de pois chiches, brocolis & coulis (sur riz)",
        ingredients=[
            Ingredient("Pois chiches en boîte", "265g égouttés", "Épicerie salée", ["pois chiche", "pois chiches"], 1.30),
            Ingredient("Brocolis frais ou surgelés", "250g", "Fruits & Légumes", ["brocoli", "brocolis"], 1.70),
            Ingredient("Coulis de tomates", "200g", "Épicerie salée", ["coulis", "tomate"], 1.10),
            Ingredient("Riz basmati (placard)", "150g", "Épicerie salée", ["riz", "basmati"], 0.0, is_pantry=True),
        ],
        instructions_brief="Mijoter pois chiches, fleurettes de brocolis et coulis de tomates 8 min, servir sur riz.",
        steps=[
            "Fais bouillir 300 ml d'eau salée et cuis le riz 10 min à couvert.",
            "Rince les pois chiches égouttés et coupe le brocoli en petites fleurettes.",
            "Dans une casserole avec 1 c. à soupe d'huile, fais revenir les brocolis 4 min.",
            "Ajoute les pois chiches et le coulis, sale, poivre et laisse mijoter 6 min à feu doux.",
            "Sers sur le riz et mets la moitié en tupperware.",
        ],
        prep_time_min=12,
        utensils="1 casserole",
        est_cost_per_portion=2.05,
        balanced_summary="Pois chiches • Brocolis • Riz",
        contains_gluten=False,
        iron_rich=True,
        est_kcal=450,
    ),
    Recipe(
        id="boeuf_epinards_poivrons_riz",
        title="Poêlée bœuf maigre 5%, épinards, poivrons & riz (riche en fer)",
        ingredients=[
            Ingredient("Steaks hachés 5% MG", "2 pièces (200g)", "Boucherie & Volaille", ["boeuf", "steak", "hache"], 3.50),
            Ingredient("Épinards frais ou surgelés", "200g", "Fruits & Légumes", ["epinard", "epinards"], 1.50),
            Ingredient("Poivron rouge", "1 pièce", "Fruits & Légumes", ["poivron", "poivrons"], 1.10),
            Ingredient("Riz basmati (placard)", "120g", "Épicerie salée", ["riz", "basmati"], 0.0, is_pantry=True),
        ],
        instructions_brief="Dorer le bœuf haché avec poivron rouge (vitamine C) et épinards, servir sur riz.",
        steps=[
            "Cuis le riz 10 min dans l'eau bouillante salée.",
            "Coupe le poivron en petits dés et fais-le revenir 4 min dans une poêle huilée (1 c. à café d'huile).",
            "Ajoute les steaks hachés émiettés et cuis 4 min jusqu'à coloration.",
            "Ajoute les épinards, sale, poivre et mélange 3 min.",
            "Sers avec le riz.",
        ],
        prep_time_min=12,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=3.05,
        balanced_summary="Bœuf 5% • Épinards & Poivron (Vit. C) • Riz",
        contains_gluten=False,
        iron_rich=True,
        est_kcal=460,
    ),
    Recipe(
        id="oeufs_lentilles_tomates_quinoa",
        title="Bowl tiède lentilles vertes, tomates cerises, œufs & quinoa",
        ingredients=[
            Ingredient("Lentilles vertes en boîte", "265g égouttées", "Épicerie salée", ["lentille", "lentilles"], 1.25),
            Ingredient("Œufs plein air", "4 pièces", "Crèmerie & Fromages", ["oeuf", "oeufs"], 1.50),
            Ingredient("Tomates cerises", "200g", "Fruits & Légumes", ["tomate", "tomates"], 1.60),
            Ingredient("Quinoa / Sarrasin (placard)", "100g", "Épicerie salée", ["quinoa", "sarrasin"], 0.0, is_pantry=True),
        ],
        instructions_brief="Cuire quinoa et œufs mollets, mélanger lentilles tiédies et tomates cerises (vitamine C).",
        steps=[
            "Rince le quinoa et cuis-le 12 min dans 2 fois son volume d'eau salée.",
            "Cuis les œufs 6 à 7 min dans l'eau bouillante, puis passe-les sous l'eau froide et écale-les.",
            "Coupe les tomates cerises en deux et réchauffe les lentilles 2 min.",
            "Assemble quinoa, lentilles, tomates cerises et œufs coupés en deux. Un filet de citron, sel, poivre.",
        ],
        prep_time_min=14,
        utensils="1 casserole",
        est_cost_per_portion=2.20,
        balanced_summary="Œufs & Lentilles • Tomates (Vit. C) • Quinoa",
        contains_gluten=False,
        iron_rich=True,
        est_kcal=430,
    ),
    Recipe(
        id="poisson_blanc_courgettes_riz",
        title="Filet de colin citronné, courgettes poêlées & riz",
        ingredients=[
            Ingredient("Filets de colin (surgelé)", "250g", "Surgelés", ["colin", "cabillaud", "poisson"], 2.80),
            Ingredient("Courgettes", "2 pièces", "Fruits & Légumes", ["courgette", "courgettes"], 1.40),
            Ingredient("Citron", "1 pièce", "Fruits & Légumes", ["citron"], 0.60),
            Ingredient("Riz basmati (placard)", "120g", "Épicerie salée", ["riz", "basmati"], 0.0, is_pantry=True),
        ],
        instructions_brief="Poêler les filets de colin avec les courgettes et un jus de citron, servir sur riz.",
        steps=[
            "Fais bouillir 300 ml d'eau salée et cuis le riz 10 min à couvert.",
            "Coupe les courgettes en rondelles fines et fais-les revenir 5 min avec 1 c. à café d'huile.",
            "Ajoute les filets de colin, sale, poivre et cuis 3 min par face.",
            "Presse le demi-citron dessus en fin de cuisson et sers avec le riz.",
        ],
        prep_time_min=12,
        utensils="1 poêle, 1 casserole",
        est_cost_per_portion=2.40,
        balanced_summary="Colin • Courgettes & Citron (Vit. C) • Riz",
        contains_gluten=False,
        iron_rich=False,
        est_kcal=400,
    ),
]

ALL_WEEK_PAIRS: List[Tuple[str, str]] = [
    ("Lundi soir", "Mardi midi"),
    ("Mardi soir", "Mercredi midi"),
    ("Mercredi soir", "Jeudi midi"),
    ("Jeudi soir", "Vendredi midi"),
]


class MealPlanner:
    """Orchestrateur de planning V2 connecté à SQLite et Gemini 2.5 Flash."""

    MODEL_NAME = "gemini-2.5-flash"

    def __init__(
        self,
        db: Optional[RepasDB] = None,
        channel_id: Optional[str] = None,
        api_key: Optional[str] = None,
        client: Any = None,
    ):
        self.db = db or RepasDB(":memory:")
        self.channel_id = str(channel_id) if channel_id is not None and str(channel_id).strip() else self.db.default_channel_id
        self.api_key = os.getenv("GEMINI_API_KEY") if api_key is None else api_key
        if self.api_key in (None, "", "your_gemini_api_key_here"):
            self.api_key = None

        if client is not None:
            self.client = client
        elif self.api_key and GENAI_AVAILABLE:
            try:
                self.client = genai.Client(api_key=self.api_key)
                logger.info("Client Gemini initialisé (%s)", self.MODEL_NAME)
            except Exception as err:
                logger.warning("Échec d'initialisation Gemini: %s", err)
                self.client = None
        else:
            self.client = None

    # =================================================================
    # Helpers profil / placard / magasins
    # =================================================================

    def _get_max_cost(self, profile: Dict[str, str]) -> float:
        try:
            val = float(profile.get("max_cost_per_portion", MAX_COST_PER_PORTION_EUR))
            return val if val > 0 else MAX_COST_PER_PORTION_EUR
        except (ValueError, TypeError):
            return MAX_COST_PER_PORTION_EUR

    def _get_max_prep_min(self, profile: Dict[str, str]) -> int:
        try:
            val = int(profile.get("max_prep_min", 15))
            return val if val > 0 else 15
        except (ValueError, TypeError):
            return 15

    def detect_requested_store(self, user_text: str) -> Optional[str]:
        norm = normalize_text(user_text)
        has_leclerc = "leclerc" in norm
        has_monoprix = "monoprix" in norm or "monop " in norm
        if has_leclerc and not has_monoprix:
            return "leclerc"
        if has_monoprix and not has_leclerc:
            return "monoprix"
        return None

    def detect_requested_lunches(self, user_text: str) -> Set[str]:
        """Détecte les déjeuners explicitement demandés en mode dinner_only."""
        norm = normalize_text(user_text)
        requested: Set[str] = set()
        if any(p in norm for p in ("tous les midis", "tout les midis", "avec les midis", "tupperware toute la semaine")):
            return {lunch for _, lunch in ALL_WEEK_PAIRS}
        for _, lunch_day in ALL_WEEK_PAIRS:
            day_word = normalize_text(lunch_day.split()[0])
            if f"{day_word} midi" in norm or f"midi {day_word}" in norm:
                requested.add(lunch_day)
        return requested

    def _is_pantry_item(self, item_name: str, pantry_items: List[Dict[str, str]]) -> bool:
        item_norm = normalize_text(item_name)
        if not item_norm:
            return False
        item_tokens = _tokenize(item_name)
        for p in pantry_items:
            p_key = p.get("item_key") or normalize_text(p.get("display_name", ""))
            if not p_key:
                continue
            if item_norm == p_key:
                return True
            p_tokens = _tokenize(p.get("display_name", ""))
            if p_tokens and item_tokens and p_tokens <= item_tokens:
                # Évite que "riz" exclue "chorizo", déjà garanti par les tokens entiers
                # Évite aussi que "huile" exclue un plat contenant "huile de truffe" ? acceptable pour placard
                return True
        return False

    def _enrich_shopping_list(
        self,
        raw_items: List[Dict[str, Any]],
        pantry_items: List[Dict[str, str]],
        pantry_staples_used: List[str],
        forced_store: Optional[str] = None,
    ) -> Tuple[List[ShoppingItem], StoreComparison, List[str]]:
        """Filtre le placard, associe les vrais prix Leclerc/Monoprix et compare les deux paniers."""
        deduped: Dict[str, ShoppingItem] = {}
        staples = list(pantry_staples_used)

        for raw in raw_items:
            name = (raw.get("name") or "").strip()
            if not name:
                continue
            if self._is_pantry_item(name, pantry_items):
                clean = name.replace(" (placard)", "")
                if clean not in staples:
                    staples.append(clean)
                continue

            dept = (raw.get("department") or "Épicerie salée").strip()
            qty = (raw.get("quantity") or "").strip()
            est = float(raw.get("estimated_price") or 0.0)
            if est <= 0:
                est = _DEPT_DEFAULT_PRICE.get(dept, 2.50)

            key = normalize_text(name)
            if key in deduped:
                existing = deduped[key]
                if qty and qty not in existing.quantity:
                    existing.quantity = f"{existing.quantity} + {qty}" if existing.quantity else qty
                continue

            rec_leclerc = self.db.find_best_price(name, "leclerc")
            rec_monoprix = self.db.find_best_price(name, "monoprix")

            if rec_leclerc:
                p_lec = round(float(rec_leclerc["price"]), 2)
                s_lec = rec_leclerc["source"]
                pr_lec = rec_leclerc.get("promo_details") or ""
            else:
                p_lec = round(est, 2)
                s_lec = "estimated"
                pr_lec = ""

            if rec_monoprix:
                p_mon = round(float(rec_monoprix["price"]), 2)
                s_mon = rec_monoprix["source"]
                pr_mon = rec_monoprix.get("promo_details") or ""
            else:
                p_mon = round(est, 2)
                s_mon = "estimated"
                pr_mon = ""

            deduped[key] = ShoppingItem(
                name=name,
                department=dept,
                quantity=qty,
                estimated_price=round(est, 2),
                price_leclerc=p_lec,
                source_leclerc=s_lec,
                promo_leclerc=pr_lec,
                price_monoprix=p_mon,
                source_monoprix=s_mon,
                promo_monoprix=pr_mon,
            )

        shopping_list = sorted(deduped.values(), key=lambda x: (x.department, x.name.lower()))
        lec_total = round(sum(i.price_leclerc for i in shopping_list), 2)
        mon_total = round(sum(i.price_monoprix for i in shopping_list), 2)
        lec_real = sum(1 for i in shopping_list if i.source_leclerc != "estimated")
        mon_real = sum(1 for i in shopping_list if i.source_monoprix != "estimated")
        recommended = "leclerc" if lec_total <= mon_total else "monoprix"
        if forced_store in VALID_STORES:
            recommended_display = recommended
        else:
            recommended_display = recommended

        comparison = StoreComparison(
            leclerc_total=lec_total,
            leclerc_real_count=lec_real,
            monoprix_total=mon_total,
            monoprix_real_count=mon_real,
            total_items=len(shopping_list),
            recommended_store=recommended_display,
        )
        return shopping_list, comparison, staples

    # =================================================================
    # Prompts Gemini enrichis par SQLite
    # =================================================================

    def _build_system_prompt(self, profile: Dict[str, str]) -> str:
        owner = profile.get("owner_name") or "l'utilisateur"
        equipment = profile.get("equipment") or "1 poêle, 1 casserole, micro-ondes"
        max_prep = self._get_max_prep_min(profile)
        max_cost = self._get_max_cost(profile)
        dislikes = profile.get("dislikes") or "aucun"
        prefs = profile.get("preferences") or "aucune préférence particulière"
        dietary_goals = (profile.get("dietary_goals") or "").strip()
        meal_mode = (profile.get("meal_mode") or "tupperware_x2").strip()

        goals_block = ""
        if dietary_goals:
            goals_block = (
                f"\nOBJECTIFS & CONTRAINTES NUTRITIONNELLES (PRIORITAIRES) :\n"
                f"- {dietary_goals}\n"
            )
            if any(k in normalize_text(dietary_goals) for k in ("calor", "kcal", "deficit")):
                goals_block += (
                    "- Renseigne obligatoirement estimated_kcal_per_portion (estimation réaliste en kcal par portion, cible ~400-550 kcal).\n"
                )

        if meal_mode == "dinner_only":
            rhythm_block = (
                "1. PÉRIODE & RYTHME (DÎNERS UNIQUEMENT PAR DÉFAUT) :\n"
                "   - Duos possibles : (Lundi soir, Mardi midi), (Mardi soir, Mercredi midi), (Mercredi soir, Jeudi midi), (Jeudi soir, Vendredi midi).\n"
                "   - PAR DÉFAUT, planifie UNIQUEMENT les DÎNERS du Lundi soir au Jeudi soir en 1 PORTION (pas de créneau déjeuner le midi).\n"
                "   - EXCEPTION : si le message demande explicitement un ou plusieurs midis (ex: 'j'ai besoin de mercredi midi'), "
                "cuisine le dîner de la veille en 2 PORTIONS et ajoute ce créneau déjeuner tupperware (is_cooked=false).\n"
                "2. QUANTITÉS :\n"
                "   - Pour un dîner sans déjeuner le lendemain : recipe_ingredients pour 1 portion.\n"
                "   - Pour un dîner avec tupperware demandé le lendemain : recipe_ingredients pour 2 portions.\n"
            )
        else:
            rhythm_block = (
                "1. PÉRIODE & CRÉNEAUX :\n"
                "   - Présent en appartement du Lundi soir au Vendredi midi.\n"
                "   - Duos possibles : (Lundi soir, Mardi midi), (Mardi soir, Mercredi midi), (Mercredi soir, Jeudi midi), (Jeudi soir, Vendredi midi).\n"
                "   - Planifie UNIQUEMENT les duos restants selon la date courante ou la demande explicite.\n"
                "2. RÈGLE D'OR DU TUPPERWARE :\n"
                "   - L'étudiant ne cuisine JAMAIS le midi.\n"
                "   - Chaque dîner préparé le soir est cuisiné en DOUBLE PORTION (1 part le soir + 1 part en tupperware le lendemain midi).\n"
                "   - Les déjeuners ont toujours is_cooked=false.\n"
            )

        return (
            f"Tu es MealOps, un chef cuisinier expert en organisation des repas pour {owner}.\n"
            "Ta mission est de concevoir un planning de repas équilibrés et la liste de courses optimale.\n\n"
            f"PROFIL FIXE :\n"
            f"- Matériel disponible : {equipment}\n"
            f"- Temps de préparation maximum : {max_prep} minutes\n"
            f"- Budget maximum par repas (1 portion) : {max_cost:.2f} €\n"
            f"- Aliments bannis / allergies (INTERDITS) : {dislikes}\n"
            f"- Préférences / goûts : {prefs}\n"
            f"{goals_block}\n"
            "RÈGLES LOGISTIQUES STRICTES :\n"
            f"{rhythm_block}"
            "3. PRIORITÉ ABSOLUE AUX RESTES :\n"
            "   - Intègre en priorité dès le premier créneau les plats et ingrédients mentionnés dans le message.\n"
            "4. ÉQUILIBRE ALIMENTAIRE OBLIGATOIRE :\n"
            "   - Chaque dîner cuisiné (is_cooked=true) DOIT inclure : 1 protéine + 1 légume + 1 féculent.\n"
            "   - Renseigne balanced_summary au format court 'Protéine • Légume • Féculent'.\n"
            "5. PLACARD & COURSES :\n"
            "   - Ne mets JAMAIS dans shopping_list un article déjà listé dans le placard.\n"
            "   - Liste ces articles utilisés dans pantry_staples_used.\n"
            "   - Donne dans estimated_price une estimation réaliste en euros (> 0) de chaque produit à acheter.\n"
            "   - N'INVENTE JAMAIS de promotions : utilise uniquement les promos explicitement fournies.\n"
            "6. RECETTE DÉTAILLÉE POUR DÉBUTANT :\n"
            "   - Pour chaque dîner cuisiné (is_cooked=true) : recipe_ingredients et recipe_steps (4 à 7 étapes concrètes : feu, durées, sel/poivre, cuisson).\n"
            "   - Laisse recipe_ingredients et recipe_steps vides pour les déjeuners/tupperwares et restes.\n"
        )

    def _format_context_block(self) -> str:
        pantry = self.db.get_pantry(channel_id=self.channel_id)
        pantry_text = ", ".join(p["display_name"] for p in pantry) if pantry else "Aucun"

        recent = self.db.get_recent_meals(days=21, limit=12, channel_id=self.channel_id)
        recent_text = (
            "\n".join(f"- {m['dish_title']} ({m['cooked_date']})" for m in recent)
            if recent else "Aucun plat récent enregistré."
        )

        favs = self.db.get_favorite_meals(limit=10, channel_id=self.channel_id)
        favs_text = (
            "\n".join(f"- {m['dish_title']}" for m in favs)
            if favs else "Aucun favori enregistré."
        )

        promos = self.db.get_active_promos()
        promos_text = (
            "\n".join(
                f"- [{STORE_LABELS.get(p['store'], p['store'])}] {p['display_name']} : {p['price']:.2f} € ({p['promo_details'] or 'promo'})"
                for p in promos[:20]
            )
            if promos else "Aucune promotion réelle enregistrée."
        )

        prices = self.db.get_known_prices_summary(limit=40)
        prices_text = (
            "\n".join(
                f"- [{STORE_LABELS.get(p['store'], p['store'])} | {p['source']}] {p['display_name']} : {p['price']:.2f} € {p.get('unit_quantity', '')}".strip()
                for p in prices
            )
            if prices else "Aucun prix réel enregistré en base."
        )

        return (
            f"=== PLACARD PERMANENT (NE PAS METTRE EN COURSES) ===\n{pantry_text}\n\n"
            f"=== REPAS RÉCENTS (À ÉVITER DE RÉPÉTER) ===\n{recent_text}\n\n"
            f"=== PLATS FAVORIS (À PRIVILÉGIER DE TEMPS EN TEMPS) ===\n{favs_text}\n\n"
            f"=== PROMOTIONS RÉELLES ACTIVES ===\n{promos_text}\n\n"
            f"=== PRIX RÉELS ENREGISTRÉS EN BASE ===\n{prices_text}\n"
        )

    def _request_gemini_json(self, prompt: str, config: Any) -> Dict[str, Any]:
        response = self.client.models.generate_content(
            model=self.MODEL_NAME,
            contents=prompt,
            config=config,
        )
        return json.loads(response.text)

    @staticmethod
    def _find_over_budget_dishes(parsed_data: Dict[str, Any], max_cost: float) -> List[str]:
        limit = max_cost * BUDGET_TOLERANCE
        return [
            s.get("dish_title", "?")
            for s in parsed_data.get("schedule", [])
            if s.get("is_cooked") and float(s.get("cost_per_portion_eur") or 0.0) > limit
        ]

    def _call_gemini_planner(
        self,
        user_text: str,
        profile: Dict[str, str],
        forced_store: Optional[str],
        current_date: Optional[datetime] = None,
    ) -> WeeklyPlan:
        now = current_date or datetime.now()
        day_names_fr = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
        current_day_str = f"{day_names_fr[now.weekday()]} {now.strftime('%d/%m/%Y %H:%M')}"
        max_cost = self._get_max_cost(profile)

        user_prompt = (
            f"=== CONTEXTE ACTUEL ===\n"
            f"Date et heure : {current_day_str} (weekday index {now.weekday()})\n\n"
            f"=== MESSAGE DE L'ÉTUDIANT ===\n\"{user_text}\"\n\n"
            f"{self._format_context_block()}\n"
            f"Mission : Génère le planning équilibré (1 protéine + 1 légume + 1 féculent par dîner) et la liste de courses."
        )

        config = types.GenerateContentConfig(
            system_instruction=self._build_system_prompt(profile),
            response_mime_type="application/json",
            response_schema=GeminiPlanResponseSchema,
            temperature=0.25,
        )

        parsed_data = self._request_gemini_json(user_prompt, config)

        over_budget = self._find_over_budget_dishes(parsed_data, max_cost)
        if over_budget:
            logger.warning("Repas au-dessus du budget (%s). Relance Gemini.", over_budget)
            retry_prompt = (
                f"{user_prompt}\n\n"
                f"ATTENTION : ta proposition dépassait {max_cost:.2f} € / repas pour : {', '.join(over_budget)}. "
                f"Remplace ces plats par des recettes moins chères (œufs, lentilles, pois chiches, poulet, thon...) "
                f"en gardant l'équilibre protéine + légume + féculent."
            )
            try:
                parsed_data = self._request_gemini_json(retry_prompt, config)
            except Exception as err:
                logger.warning("Seconde tentative Gemini échouée (%s).", err)

        meal_mode = (profile.get("meal_mode") or "tupperware_x2").strip()
        raw_schedule = parsed_data.get("schedule", [])
        lunch_days_present = {
            s.get("day") for s in raw_schedule if s.get("meal_type") == "Déjeuner" or not s.get("is_cooked", True) and "midi" in str(s.get("day", "")).lower()
        }
        pair_map = dict(ALL_WEEK_PAIRS)

        schedule = [
            MealSlot(
                day=s["day"],
                meal_type=s["meal_type"],
                dish_title=s["dish_title"],
                is_cooked=bool(s.get("is_cooked", True)),
                tupperware_origin=s.get("tupperware_origin"),
                notes=s.get("notes", ""),
                prep_time_min=int(s.get("prep_time_min") or 10),
                utensils=s.get("utensils", ""),
                balanced_summary=s.get("balanced_summary", ""),
                ingredients=list(s.get("recipe_ingredients") or []),
                steps=list(s.get("recipe_steps") or []),
                cost_per_portion=float(s.get("cost_per_portion_eur") or 0.0),
                estimated_kcal=int(s.get("estimated_kcal_per_portion") or 0),
                portions=(
                    1
                    if meal_mode == "dinner_only" and s.get("is_cooked", True) and pair_map.get(s["day"]) not in lunch_days_present
                    else 2
                ),
            )
            for s in raw_schedule
        ]

        preparations = [
            PlannedPreparation(
                slot_name=p.get("slot_name", "Préparation"),
                recipe_title=p.get("recipe_title", ""),
                portions=int(p.get("portions") or (1 if meal_mode == "dinner_only" else 2)),
                dinner_day=p.get("dinner_day", ""),
                lunch_day=p.get("lunch_day", ""),
                is_weekend_item=bool(p.get("is_weekend_item", False)),
                source_notes=p.get("source_notes", ""),
                prep_time_min=int(p.get("prep_time_min") or 10),
                utensils=p.get("utensils", ""),
            )
            for p in parsed_data.get("preparations", [])
        ]

        pantry_items = self.db.get_pantry(channel_id=self.channel_id)
        shopping_list, comparison, staples_used = self._enrich_shopping_list(
            raw_items=parsed_data.get("shopping_list", []),
            pantry_items=pantry_items,
            pantry_staples_used=list(parsed_data.get("pantry_staples_used") or []),
            forced_store=forced_store,
        )

        selected_store = forced_store if forced_store in VALID_STORES else comparison.recommended_store
        plan = WeeklyPlan(
            schedule=schedule,
            preparations=preparations,
            shopping_list=shopping_list,
            weekend_items_used=list(parsed_data.get("weekend_items_used") or []),
            pantry_staples_used=staples_used,
            start_day=parsed_data.get("start_day") or (schedule[0].day if schedule else "Lundi soir"),
            selected_store=selected_store,
            forced_store=forced_store,
            comparison=comparison,
            used_fallback=False,
            fallback_reason="",
        )
        plan.sync_total_for_store(selected_store)
        return plan

    # =================================================================
    # Moteur de secours local (honnête, respecte profil & historique)
    # =================================================================

    def detect_start_day_index(
        self,
        user_text: str,
        current_date: Optional[datetime] = None,
    ) -> int:
        norm_text = normalize_text(user_text)
        # Ne pas confondre un midi ponctuel ("avec mercredi midi") avec le jour de début du planning
        cleaned = re.sub(
            r"\b(?:lundi|mardi|mercredi|jeudi|vendredi)\s+midi\b|\bmidi\s+(?:lundi|mardi|mercredi|jeudi|vendredi)\b",
            "",
            norm_text,
        )
        if "mercredi" in cleaned:
            return 2
        if "jeudi" in cleaned:
            return 3
        if "mardi" in cleaned:
            return 1
        if "lundi" in cleaned or "semaine" in cleaned:
            return 0
        now = current_date or datetime.now()
        return now.weekday() if now.weekday() in (0, 1, 2, 3) else 0

    def parse_user_inventory(self, raw_text: str) -> Tuple[List[str], List[str]]:
        clean_text = raw_text
        for prefix in ["!planning", "/planning", "planning"]:
            if clean_text.lower().startswith(prefix):
                clean_text = clean_text[len(prefix):].strip()

        clean_text = re.sub(
            r"^(ce week[- ]?end j['’]ai\s*:?|j['’]ai\s*:?|il me reste\s*:?|ramene\s*:?|voici\s*:?)",
            "",
            clean_text,
            flags=re.IGNORECASE,
        ).strip()

        if not clean_text:
            return [], []

        raw_items = re.split(r"[,;\n\r\+]|(?:\s+et\s+)", clean_text)
        cleaned_items = [it.strip() for it in raw_items if it.strip()]

        ready_dishes: List[str] = []
        raw_ingredients: List[str] = []

        keywords_ready = [
            "quiche", "tarte", "tourte", "bocal", "blanquette", "lasagne",
            "lasagnes", "gratin", "soupe", "poulet roti", "plat", "reste",
            "restes", "boeuf bourguignon", "tajine", "curry", "part de",
            "parts de", "traiteur", "portion",
        ]
        day_keywords = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "semaine", "partir de", "leclerc", "monoprix"]

        for item in cleaned_items:
            norm = normalize_text(item)
            if not norm or norm in ("rien", "aucun", "rien de special"):
                continue
            if any(dk in norm for dk in day_keywords) and len(norm.split()) <= 4 and not any(k in norm for k in keywords_ready):
                continue
            if any(k in norm for k in keywords_ready):
                ready_dishes.append(item)
            else:
                raw_ingredients.append(item)

        return ready_dishes, raw_ingredients

    def _filter_catalog(self, profile: Dict[str, str], excluded_titles: Set[str]) -> List[Recipe]:
        max_cost = self._get_max_cost(profile)
        max_prep = self._get_max_prep_min(profile)
        dislikes_tokens = _tokenize(profile.get("dislikes", ""))
        goals_norm = normalize_text(profile.get("dietary_goals", ""))
        limit_gluten = "gluten" in goals_norm

        def is_allowed(r: Recipe, check_recent: bool = True, check_gluten: bool = True) -> bool:
            if r.est_cost_per_portion > max_cost * BUDGET_TOLERANCE:
                return False
            if r.prep_time_min > max_prep:
                return False
            if check_gluten and limit_gluten and r.contains_gluten:
                return False
            if dislikes_tokens:
                recipe_text = r.title + " " + " ".join(i.name for i in r.ingredients)
                if dislikes_tokens & _tokenize(recipe_text):
                    return False
            if check_recent and normalize_text(r.title) in excluded_titles:
                return False
            return True

        filtered = [r for r in RECIPE_CATALOG if is_allowed(r, check_recent=True, check_gluten=True)]
        if filtered:
            return filtered
        relaxed_recent = [r for r in RECIPE_CATALOG if is_allowed(r, check_recent=False, check_gluten=True)]
        if relaxed_recent:
            return relaxed_recent
        relaxed_gluten = [r for r in RECIPE_CATALOG if is_allowed(r, check_recent=False, check_gluten=False)]
        return relaxed_gluten if relaxed_gluten else list(RECIPE_CATALOG)

    def _score_recipe(
        self,
        recipe: Recipe,
        raw_inventory: List[str],
        used_ids: Set[str],
        pantry_items: List[Dict[str, str]],
        dietary_goals: str = "",
    ) -> float:
        if recipe.id in used_ids:
            return -100.0
        score = 10.0
        goals_norm = normalize_text(dietary_goals)
        if "fer" in goals_norm and recipe.iron_rich:
            score += 12.0
        if ("calor" in goals_norm or "kcal" in goals_norm or "deficit" in goals_norm) and recipe.est_kcal <= 480:
            score += 6.0

        norm_inv = [normalize_text(it) for it in raw_inventory]

        for ing in recipe.ingredients:
            if self._is_pantry_item(ing.name, pantry_items):
                continue
            kws = [normalize_text(k) for k in ing.keywords]
            if any(any(kw in inv for kw in kws) for inv in norm_inv):
                score += 15.0
                continue
            # Bonus si un vrai prix promo ou ticket existe en SQLite
            for store in VALID_STORES:
                best = self.db.find_best_price(ing.name, store)
                if best:
                    if best["source"] == "promo":
                        score += 6.0
                    elif best["source"] == "ticket":
                        score += 3.0
                    break
        return score

    def _fallback_rule_based_plan(
        self,
        user_text: str,
        profile: Dict[str, str],
        forced_store: Optional[str],
        fallback_reason: str,
        current_date: Optional[datetime] = None,
    ) -> WeeklyPlan:
        ready_dishes, raw_inventory = self.parse_user_inventory(user_text)
        start_index = self.detect_start_day_index(user_text, current_date=current_date)
        active_pairs = ALL_WEEK_PAIRS[start_index:] or [ALL_WEEK_PAIRS[-1]]

        pantry_items = self.db.get_pantry(channel_id=self.channel_id)
        recent_titles = {
            normalize_text(m["dish_title"])
            for m in self.db.get_recent_meals(days=21, channel_id=self.channel_id)
        }
        candidates = self._filter_catalog(profile, recent_titles)
        dietary_goals = profile.get("dietary_goals", "")
        meal_mode = (profile.get("meal_mode") or "tupperware_x2").strip()
        requested_lunches = self.detect_requested_lunches(user_text)
        show_kcal = any(k in normalize_text(dietary_goals) for k in ("calor", "kcal", "deficit"))

        schedule: List[MealSlot] = []
        preparations: List[PlannedPreparation] = []
        weekend_items_used: List[str] = []
        raw_shopping: List[Dict[str, Any]] = []
        pantry_staples_used: List[str] = []
        used_ids: Set[str] = set()
        ready_pool = list(ready_dishes)
        cooking_slots: List[Tuple[str, str]] = []

        for idx, (dinner_day, lunch_day) in enumerate(active_pairs):
            include_lunch = (meal_mode != "dinner_only") or (lunch_day in requested_lunches)
            if ready_pool and idx == 0:
                first_dish = ready_pool.pop(0)
                weekend_items_used.append(first_dish)
                schedule.append(
                    MealSlot(
                        day=dinner_day,
                        meal_type="Dîner",
                        dish_title=f"Plat maison : {first_dish}",
                        is_cooked=False,
                        notes="À réchauffer en priorité (fraîcheur maximale)",
                        prep_time_min=3,
                        utensils="Micro-ondes",
                        portions=2 if include_lunch else 1,
                    )
                )
                if include_lunch:
                    if ready_pool:
                        second_dish = ready_pool.pop(0)
                        weekend_items_used.append(second_dish)
                        schedule.append(
                            MealSlot(
                                day=lunch_day,
                                meal_type="Déjeuner",
                                dish_title=f"Reste : {second_dish}",
                                is_cooked=False,
                                notes="Tupperware maison prêt à emporter (0 min cuisine)",
                                prep_time_min=0,
                            )
                        )
                    else:
                        schedule.append(
                            MealSlot(
                                day=lunch_day,
                                meal_type="Déjeuner",
                                dish_title=f"Tupperware maison : {first_dish} (2e part)",
                                is_cooked=False,
                                tupperware_origin=dinner_day,
                                notes="Réchauffage simple au micro-ondes (0 min cuisine)",
                                prep_time_min=0,
                            )
                        )
                preparations.append(
                    PlannedPreparation(
                        slot_name="Restes",
                        recipe_title=first_dish,
                        portions=2 if include_lunch else 1,
                        dinner_day=dinner_day,
                        lunch_day=lunch_day if include_lunch else "",
                        is_weekend_item=True,
                        source_notes="Plat déjà préparé",
                        prep_time_min=3,
                        utensils="Micro-ondes",
                    )
                )
            else:
                cooking_slots.append((dinner_day, lunch_day))

        norm_inventory = [normalize_text(it) for it in raw_inventory]

        for dinner_day, lunch_day in cooking_slots:
            include_lunch = (meal_mode != "dinner_only") or (lunch_day in requested_lunches)
            portions = 2 if include_lunch else 1

            pool = [r for r in candidates if r.id not in used_ids] or list(candidates)
            best_recipe = max(
                pool,
                key=lambda r: self._score_recipe(r, raw_inventory, used_ids, pantry_items, dietary_goals),
            )
            used_ids.add(best_recipe.id)

            dinner_note = (
                "Cuisiner en DOUBLE portion (1 part ce soir + 1 part en tupperware pour demain midi)"
                if include_lunch
                else "1 portion (dîner uniquement)"
            )
            schedule.append(
                MealSlot(
                    day=dinner_day,
                    meal_type="Dîner",
                    dish_title=best_recipe.title,
                    is_cooked=True,
                    notes=dinner_note,
                    prep_time_min=best_recipe.prep_time_min,
                    utensils=best_recipe.utensils,
                    balanced_summary=best_recipe.balanced_summary,
                    ingredients=[_format_ingredient(i) for i in best_recipe.ingredients],
                    steps=list(best_recipe.steps) or [best_recipe.instructions_brief],
                    cost_per_portion=best_recipe.est_cost_per_portion,
                    estimated_kcal=best_recipe.est_kcal if show_kcal else 0,
                    portions=portions,
                )
            )
            if include_lunch:
                schedule.append(
                    MealSlot(
                        day=lunch_day,
                        meal_type="Déjeuner",
                        dish_title=f"Tupperware : {best_recipe.title}",
                        is_cooked=False,
                        tupperware_origin=dinner_day,
                        notes="Reste de la veille en tupperware — 0 min de cuisine le midi",
                        prep_time_min=0,
                        cost_per_portion=best_recipe.est_cost_per_portion,
                        estimated_kcal=best_recipe.est_kcal if show_kcal else 0,
                    )
                )
            preparations.append(
                PlannedPreparation(
                    slot_name=f"Préparation {len(preparations) + 1}",
                    recipe_title=best_recipe.title,
                    portions=portions,
                    dinner_day=dinner_day,
                    lunch_day=lunch_day if include_lunch else "",
                    is_weekend_item=False,
                    source_notes=f"~{best_recipe.prep_time_min} min | {best_recipe.utensils}",
                    prep_time_min=best_recipe.prep_time_min,
                    utensils=best_recipe.utensils,
                )
            )

            for ing in best_recipe.ingredients:
                clean_name = ing.name.replace(" (placard)", "")
                if ing.is_pantry or self._is_pantry_item(clean_name, pantry_items):
                    if clean_name not in pantry_staples_used:
                        pantry_staples_used.append(clean_name)
                    continue
                kws = [normalize_text(k) for k in ing.keywords] or [normalize_text(clean_name)]
                brought = False
                for inv in norm_inventory:
                    if any(kw in inv for kw in kws):
                        brought = True
                        if inv not in weekend_items_used:
                            weekend_items_used.append(inv)
                        break
                if not brought:
                    raw_shopping.append({
                        "name": clean_name,
                        "department": ing.department,
                        "quantity": ing.quantity,
                        "estimated_price": ing.estimated_price,
                    })

        shopping_list, comparison, staples_used = self._enrich_shopping_list(
            raw_items=raw_shopping,
            pantry_items=pantry_items,
            pantry_staples_used=pantry_staples_used,
            forced_store=forced_store,
        )
        selected_store = forced_store if forced_store in VALID_STORES else comparison.recommended_store

        plan = WeeklyPlan(
            schedule=schedule,
            preparations=preparations,
            shopping_list=shopping_list,
            weekend_items_used=weekend_items_used,
            pantry_staples_used=staples_used,
            start_day=active_pairs[0][0],
            selected_store=selected_store,
            forced_store=forced_store,
            comparison=comparison,
            used_fallback=True,
            fallback_reason=fallback_reason,
        )
        plan.sync_total_for_store(selected_store)
        return plan

    # =================================================================
    # API publique : build_plan & swap_day
    # =================================================================

    def build_plan(
        self,
        user_text: str,
        current_date: Optional[datetime] = None,
        store_override: Optional[str] = None,
    ) -> WeeklyPlan:
        profile = self.db.get_profile(channel_id=self.channel_id)
        forced_store = store_override if store_override in VALID_STORES else self.detect_requested_store(user_text)
        if not forced_store:
            default_store = profile.get("default_store", "auto")
            if default_store in VALID_STORES:
                forced_store = default_store

        fallback_reason = ""
        if self.client:
            try:
                return self._call_gemini_planner(
                    user_text=user_text,
                    profile=profile,
                    forced_store=forced_store,
                    current_date=current_date,
                )
            except Exception as exc:
                fallback_reason = f"Erreur Gemini ({type(exc).__name__}: {str(exc)[:120]})"
                logger.warning("%s — bascule sur le moteur local.", fallback_reason)
        else:
            fallback_reason = "GEMINI_API_KEY absente ou non configurée"

        return self._fallback_rule_based_plan(
            user_text=user_text,
            profile=profile,
            forced_store=forced_store,
            fallback_reason=fallback_reason,
            current_date=current_date,
        )

    def _ingredients_from_slots(self, schedule: List[MealSlot]) -> List[Dict[str, Any]]:
        """Reconstruit une liste brute d'ingrédients à partir des dîners cuisinés d'un planning."""
        raw_items: List[Dict[str, Any]] = []
        for slot in schedule:
            if not slot.is_cooked:
                continue
            for line in slot.ingredients:
                if "—" in line:
                    name, qty = line.split("—", 1)
                elif " - " in line:
                    name, qty = line.split(" - ", 1)
                else:
                    name, qty = line, ""
                name = name.strip()
                if not name:
                    continue
                raw_items.append({
                    "name": name,
                    "quantity": qty.strip(),
                    "department": self._guess_department(name),
                    "estimated_price": _DEPT_DEFAULT_PRICE.get(self._guess_department(name), 2.50),
                })
        return raw_items

    @staticmethod
    def _guess_department(name: str) -> str:
        norm = normalize_text(name)
        if any(k in norm for k in ("poulet", "boeuf", "steak", "dinde", "jambon", "lardon", "porc", "saucisse")):
            return "Boucherie & Volaille"
        if any(k in norm for k in ("saumon", "cabillaud", "thon", "poisson", "crevette", "sardine")):
            return "Poissonnerie"
        if any(k in norm for k in ("courgette", "tomate", "carotte", "poivron", "oignon", "brocoli", "epinard", "champignon", "salade", "poireau")):
            return "Fruits & Légumes"
        if any(k in norm for k in ("oeuf", "creme", "mozzarella", "fromage", "lait", "beurre", "yaourt", "emmental", "feta")):
            return "Crèmerie & Fromages"
        return "Épicerie salée"

    def swap_day(self, plan: WeeklyPlan, dinner_day: str, reason: str = "") -> WeeklyPlan:
        """Remplace uniquement un soir (et son tupperware lendemain s'il existe)."""
        lunch_day = next((l for d, l in ALL_WEEK_PAIRS if d == dinner_day), None)
        if not lunch_day:
            raise ValueError(f"Jour inconnu : {dinner_day!r}")

        has_lunch = any(s.day == lunch_day for s in plan.schedule)
        portions = 2 if has_lunch else 1

        profile = self.db.get_profile(channel_id=self.channel_id)
        dietary_goals = profile.get("dietary_goals", "")
        show_kcal = any(k in normalize_text(dietary_goals) for k in ("calor", "kcal", "deficit"))
        other_titles = [
            s.dish_title for s in plan.schedule
            if s.is_cooked and s.day != dinner_day
        ]
        old_slot = next((s for s in plan.schedule if s.day == dinner_day), None)
        old_title = old_slot.dish_title if old_slot else ""

        new_dinner: Optional[MealSlot] = None
        new_lunch: Optional[MealSlot] = None
        staples_added: List[str] = []

        if self.client:
            try:
                reason_block = f"Contrainte / envie : \"{reason.strip()}\"" if reason.strip() else "Propose une alternative variée et équilibrée."
                scope_label = f"le duo ({dinner_day}, {lunch_day}) en 2 portions" if has_lunch else f"UNIQUEMENT le dîner {dinner_day} en 1 portion (sans déjeuner le lendemain)"
                prompt = (
                    f"Remplace {scope_label}.\n"
                    f"Ancien plat à remplacer : {old_title}\n"
                    f"Autres plats DÉJÀ prévus cette semaine (à ne pas dupliquer) : {', '.join(other_titles) or 'aucun'}\n"
                    f"{reason_block}\n\n"
                    f"{self._format_context_block()}"
                )
                config = types.GenerateContentConfig(
                    system_instruction=self._build_system_prompt(profile),
                    response_mime_type="application/json",
                    response_schema=GeminiSwapDaySchema,
                    temperature=0.4,
                )
                data = self._request_gemini_json(prompt, config)
                d_raw = data["dinner"]
                l_raw = data["lunch"]
                new_dinner = MealSlot(
                    day=dinner_day,
                    meal_type="Dîner",
                    dish_title=d_raw["dish_title"],
                    is_cooked=True,
                    notes=d_raw.get("notes") or ("Cuisiner en DOUBLE portion (tupperware demain midi)" if has_lunch else "1 portion (dîner uniquement)"),
                    prep_time_min=int(d_raw.get("prep_time_min") or 10),
                    utensils=d_raw.get("utensils", ""),
                    balanced_summary=d_raw.get("balanced_summary", ""),
                    ingredients=list(d_raw.get("recipe_ingredients") or []),
                    steps=list(d_raw.get("recipe_steps") or []),
                    cost_per_portion=float(d_raw.get("cost_per_portion_eur") or 0.0),
                    estimated_kcal=int(d_raw.get("estimated_kcal_per_portion") or 0),
                    portions=portions,
                )
                if has_lunch:
                    new_lunch = MealSlot(
                        day=lunch_day,
                        meal_type="Déjeuner",
                        dish_title=l_raw.get("dish_title") or f"Tupperware : {new_dinner.dish_title}",
                        is_cooked=False,
                        tupperware_origin=dinner_day,
                        notes=l_raw.get("notes") or "Reste de la veille en tupperware — 0 min de cuisine le midi",
                        prep_time_min=0,
                        cost_per_portion=new_dinner.cost_per_portion,
                        estimated_kcal=new_dinner.estimated_kcal,
                    )
                staples_added = list(data.get("pantry_staples_used") or [])
            except Exception as exc:
                logger.warning("swap_day Gemini échoué (%s) — repli sur le catalogue local.", exc)

        if new_dinner is None:
            avoid = {normalize_text(t) for t in other_titles + [old_title]}
            reason_tokens = _tokenize(reason)
            candidates = self._filter_catalog(profile, avoid)
            if reason_tokens and ("sans" in normalize_text(reason)):
                candidates = [
                    r for r in candidates
                    if not (reason_tokens & _tokenize(r.title + " " + " ".join(i.name for i in r.ingredients)))
                ] or candidates
            chosen = candidates[0]
            new_dinner = MealSlot(
                day=dinner_day,
                meal_type="Dîner",
                dish_title=chosen.title,
                is_cooked=True,
                notes="Cuisiner en DOUBLE portion (1 part ce soir + 1 part en tupperware pour demain midi)" if has_lunch else "1 portion (dîner uniquement)",
                prep_time_min=chosen.prep_time_min,
                utensils=chosen.utensils,
                balanced_summary=chosen.balanced_summary,
                ingredients=[_format_ingredient(i) for i in chosen.ingredients],
                steps=list(chosen.steps),
                cost_per_portion=chosen.est_cost_per_portion,
                estimated_kcal=chosen.est_kcal if show_kcal else 0,
                portions=portions,
            )
            if has_lunch:
                new_lunch = MealSlot(
                    day=lunch_day,
                    meal_type="Déjeuner",
                    dish_title=f"Tupperware : {chosen.title}",
                    is_cooked=False,
                    tupperware_origin=dinner_day,
                    notes="Reste de la veille en tupperware — 0 min de cuisine le midi",
                    prep_time_min=0,
                    cost_per_portion=chosen.est_cost_per_portion,
                    estimated_kcal=chosen.est_kcal if show_kcal else 0,
                )

        new_schedule: List[MealSlot] = []
        for s in plan.schedule:
            if s.day == dinner_day:
                new_schedule.append(new_dinner)
            elif has_lunch and s.day == lunch_day and new_lunch is not None:
                new_schedule.append(new_lunch)
            else:
                new_schedule.append(s)

        new_preparations: List[PlannedPreparation] = []
        for p in plan.preparations:
            if p.dinner_day == dinner_day:
                new_preparations.append(
                    PlannedPreparation(
                        slot_name=p.slot_name,
                        recipe_title=new_dinner.dish_title,
                        portions=portions,
                        dinner_day=dinner_day,
                        lunch_day=lunch_day if has_lunch else "",
                        is_weekend_item=False,
                        source_notes=f"~{new_dinner.prep_time_min} min | {new_dinner.utensils}",
                        prep_time_min=new_dinner.prep_time_min,
                        utensils=new_dinner.utensils,
                    )
                )
            else:
                new_preparations.append(p)

        pantry_items = self.db.get_pantry(channel_id=self.channel_id)
        raw_items = self._ingredients_from_slots(new_schedule)
        # Filtre les ingrédients déjà déclarés dans weekend_items_used
        weekend_norm = [normalize_text(w) for w in plan.weekend_items_used]
        filtered_raw = [
            it for it in raw_items
            if not any(normalize_text(it["name"]) in w or w in normalize_text(it["name"]) for w in weekend_norm if len(w) >= 3)
        ]

        shopping_list, comparison, staples_used = self._enrich_shopping_list(
            raw_items=filtered_raw,
            pantry_items=pantry_items,
            pantry_staples_used=list(dict.fromkeys(plan.pantry_staples_used + staples_added)),
            forced_store=plan.forced_store,
        )

        updated = WeeklyPlan(
            schedule=new_schedule,
            preparations=new_preparations,
            shopping_list=shopping_list,
            weekend_items_used=list(plan.weekend_items_used),
            pantry_staples_used=staples_used,
            start_day=plan.start_day,
            selected_store=plan.selected_store,
            forced_store=plan.forced_store,
            comparison=comparison,
            used_fallback=plan.used_fallback,
            fallback_reason=plan.fallback_reason,
        )
        updated.sync_total_for_store(plan.selected_store)
        return updated
