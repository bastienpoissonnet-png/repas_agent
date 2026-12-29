"""Analyse d'images de tickets de caisse et prospectus promos via Gemini Vision."""

from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta
from typing import Any, List, Literal, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger("vision_parser")

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False


class ParsedPriceItemSchema(BaseModel):
    name: str = Field(description="Nom lisible du produit alimentaire en français (abréviations décodées)")
    price: float = Field(
        description="Prix UNITAIRE d'1 seul article en euros (> 0), PAS le total de ligne si plusieurs unités ont été achetées"
    )
    quantity_bought: int = Field(
        default=1,
        description="Nombre d'unités achetées sur cette ligne (ex: 2 si 'x2', '2 x 1,89', 'QTE 2', sinon 1)",
    )
    line_total: float = Field(
        default=0.0,
        description="Montant total affiché en bout de ligne sur le ticket (ex: 3.78 pour 2 x 1.89)",
    )
    unit_quantity: str = Field(
        default="",
        description="Poids ou contenance d'UNE seule unité (ex: '400g', '1L', 'x10')",
    )
    department: str = Field(
        default="Épicerie salée",
        description="Rayon : Fruits & Légumes, Boucherie & Volaille, Poissonnerie, Crèmerie & Fromages, Épicerie salée, Surgelés, Autres",
    )
    promo_details: str = Field(default="", description="Détail promo éventuel (ex: '-30%', '2e à -50%')")


class ImageParseResultSchema(BaseModel):
    doc_type: Literal["ticket", "promo", "other"] = Field(
        description="'ticket' pour un ticket de caisse, 'promo' pour un prospectus/étiquette promo, 'other' si hors sujet"
    )
    store: Literal["leclerc", "monoprix", "unknown"] = Field(
        description="'leclerc' si E.Leclerc, 'monoprix' si Monoprix, sinon 'unknown'"
    )
    observed_date: str = Field(default="", description="Date au format YYYY-MM-DD si lisible")
    promo_expires_at: str = Field(default="", description="Date de fin de promo YYYY-MM-DD si lisible")
    items: List[ParsedPriceItemSchema] = Field(default_factory=list)
    summary: str = Field(default="", description="Résumé court en 1 phrase")


def _next_sunday_iso(from_date: Optional[date] = None) -> str:
    d = from_date or date.today()
    days_ahead = (6 - d.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return (d + timedelta(days=days_ahead)).isoformat()


def _build_vision_prompt(hint: str = "") -> str:
    prompt = (
        "Analyse ce document (photo ou PDF) lié aux courses alimentaires en France.\n"
        "1. Détermine doc_type :\n"
        "   - 'ticket' si c'est un ticket de caisse / e-ticket / reçu de courses\n"
        "   - 'promo' si c'est un prospectus, catalogue ou étiquette de promotion en rayon\n"
        "   - 'other' si ce n'est ni l'un ni l'autre\n"
        "2. Détermine store : 'leclerc' (E.Leclerc / Leclerc Drive), 'monoprix' (Monoprix / Monop'), ou 'unknown'.\n"
        "3. Extrait UNIQUEMENT les produits alimentaires/ingrédients avec un prix > 0 :\n"
        "   - Décode les abréviations de ticket français (ex: 'FILET POUL 500G' -> name='Filets de poulet', unit_quantity='500g').\n"
        "   - TRÈS IMPORTANT — ACHATS EN MULTIPLE (x2, x3, etc.) : sur les tickets français (Leclerc, Monoprix), "
        "la quantité achetée apparaît souvent comme '2 x 1,89', '2 * 1,89', 'QTE 2' ou un petit 'x2' sur la ligne juste au-dessus "
        "ou juste en dessous du libellé du produit. Renseigne toujours :\n"
        "     * quantity_bought : nombre d'unités achetées (ex: 2)\n"
        "     * line_total : montant total affiché à droite de la ligne (ex: 3.78)\n"
        "     * price : prix UNITAIRE d'une seule unité (ex: 1.89)\n"
        "     * unit_quantity : poids/contenance d'UNE seule unité (ex: '400g', sans confondre un pack de 6 avec quantity_bought)\n"
        "   - IGNORE les sacs plastiques, consignes, sous-totaux, totaux, TVA, moyens de paiement, points fidélité et lignes de remise globale déjà déduites.\n"
        "   - Pour un prospectus promo, renseigne promo_details (ex: '-30%', '2e à -50%', '30% cagnotté').\n"
        "   - Classe department parmi : 'Fruits & Légumes', 'Boucherie & Volaille', 'Poissonnerie', 'Crèmerie & Fromages', 'Épicerie salée', 'Surgelés', 'Autres'.\n"
        "4. Si la date est lisible, mets-la au format YYYY-MM-DD dans observed_date (et promo_expires_at pour une promo).\n"
    )
    if hint and hint.strip():
        prompt += f"\nIndice fourni par l'utilisateur : \"{hint.strip()}\"\n"
    return prompt


class VisionParser:
    """Parseur Gemini Vision pour tickets de caisse et prospectus promos."""

    MODEL_NAME = "gemini-2.5-flash"

    def __init__(
        self,
        api_key: Optional[str] = None,
        client: Any = None,
    ):
        self.api_key = os.getenv("GEMINI_API_KEY") if api_key is None else api_key
        if self.api_key in (None, "", "your_gemini_api_key_here"):
            self.api_key = None

        if client is not None:
            self.client = client
        elif self.api_key and GENAI_AVAILABLE:
            self.client = genai.Client(api_key=self.api_key)
        else:
            self.client = None

    def parse_image(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        hint: str = "",
    ) -> ImageParseResultSchema:
        """Analyse une photo de ticket ou de prospectus promo."""
        if not self.client:
            raise RuntimeError(
                "GEMINI_API_KEY non configurée : impossible d'analyser la photo du ticket/prospectus."
            )
        if not image_bytes:
            raise ValueError("Image vide.")

        image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type or "image/jpeg")
        prompt = _build_vision_prompt(hint)

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ImageParseResultSchema,
            temperature=0.1,
        )

        response = self.client.models.generate_content(
            model=self.MODEL_NAME,
            contents=[image_part, prompt],
            config=config,
        )

        raw_data = json.loads(response.text)
        result = ImageParseResultSchema.model_validate(raw_data)

        # Normalise les dates et filtre les articles à prix nul/négatif
        today_str = date.today().isoformat()
        if not result.observed_date or len(result.observed_date) < 10:
            result.observed_date = today_str
        else:
            result.observed_date = result.observed_date[:10]

        if result.doc_type == "promo":
            if not result.promo_expires_at or len(result.promo_expires_at) < 10:
                result.promo_expires_at = _next_sunday_iso()
            else:
                result.promo_expires_at = result.promo_expires_at[:10]
        else:
            result.promo_expires_at = ""

        cleaned_items: List[ParsedPriceItemSchema] = []
        for item in result.items:
            name = (item.name or "").strip()
            if not name:
                continue

            qty = max(1, int(item.quantity_bought or 1))
            item.quantity_bought = qty
            line_total = round(float(item.line_total or 0.0), 2)
            unit_price = round(float(item.price or 0.0), 2)

            if qty > 1:
                if line_total > 0:
                    expected_unit = round(line_total / qty, 2)
                    # Si Gemini a recopié le total de ligne dans price ou fait une erreur de division
                    if (
                        unit_price <= 0
                        or abs(unit_price - line_total) <= 0.05
                        or abs(unit_price * qty - line_total) > 0.05
                    ):
                        unit_price = expected_unit
                    item.line_total = line_total
                else:
                    item.line_total = round(unit_price * qty, 2)
            else:
                if unit_price <= 0 and line_total > 0:
                    unit_price = line_total
                item.line_total = line_total if line_total > 0 else unit_price

            if unit_price <= 0:
                continue

            item.name = name
            item.price = unit_price
            cleaned_items.append(item)

        result.items = cleaned_items
        return result

    parse_document = parse_image
