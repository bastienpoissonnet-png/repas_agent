"""Suite de tests unitaires V2 (100% isolée, sans réseau)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx

import bot
from database import RepasDB
from google_tasks_client import GoogleTasksClient
from meal_planner import MealPlanner, StoreComparison, WeeklyPlan
from open_prices_client import OpenPricesClient, infer_department
from vision_parser import ImageParseResultSchema, ParsedPriceItemSchema, VisionParser


class _FakeGeminiResponse:
    def __init__(self, payload: dict):
        self.text = json.dumps(payload, ensure_ascii=False)


class _FakeGeminiClient:
    def __init__(self, responses: list):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.models = self

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeGeminiResponse(item)


class TestDatabase(unittest.TestCase):
    def test_pantry_seeded_once_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "repas.db")
            db1 = RepasDB(db_path)
            names = [p["display_name"] for p in db1.get_pantry()]
            self.assertIn("Riz basmati", names)
            self.assertTrue(db1.remove_pantry_item("Riz basmati"))

            # Réouverture : ne doit PAS ré-insérer l'article retiré
            db2 = RepasDB(db_path)
            names2 = [p["display_name"] for p in db2.get_pantry()]
            self.assertNotIn("Riz basmati", names2)

    def test_price_priority_promo_over_ticket_over_open_prices(self):
        db = RepasDB(":memory:")
        today = date.today().isoformat()
        tomorrow = (date.today() + timedelta(days=2)).isoformat()

        db.upsert_price("Filets de poulet", "leclerc", 6.50, "open_prices", "500g", "Boucherie & Volaille", observed_at=today)
        best = db.find_best_price("Filets de poulet", "leclerc")
        self.assertEqual(best["source"], "open_prices")
        self.assertAlmostEqual(best["price"], 6.50)

        db.upsert_price("Filets de poulet", "leclerc", 5.90, "ticket", "500g", "Boucherie & Volaille", observed_at=today)
        best = db.find_best_price("poulet", "leclerc")
        self.assertEqual(best["source"], "ticket")
        self.assertAlmostEqual(best["price"], 5.90)

        db.upsert_price(
            "Filets de poulet", "leclerc", 4.50, "promo", "500g", "Boucherie & Volaille",
            promo_details="-25%", observed_at=today, expires_at=tomorrow,
        )
        best = db.find_best_price("Filets de poulet", "leclerc")
        self.assertEqual(best["source"], "promo")
        self.assertAlmostEqual(best["price"], 4.50)
        self.assertEqual(best["promo_details"], "-25%")

    def test_expired_promos_ignored_and_purged(self):
        db = RepasDB(":memory:")
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        db.upsert_price("Courgettes", "monoprix", 1.20, "promo", expires_at=yesterday)
        db.upsert_price("Courgettes", "monoprix", 2.90, "ticket")

        best = db.find_best_price("Courgettes", "monoprix")
        self.assertEqual(best["source"], "ticket")
        self.assertAlmostEqual(best["price"], 2.90)

        purged = db.purge_expired_promos()
        self.assertEqual(purged, 1)

    def test_history_favorites_and_profile(self):
        db = RepasDB(":memory:")
        db.add_meal_history("Dahl lentilles", "Lundi soir", 1.8)
        self.assertEqual(len(db.get_recent_meals(days=21)), 1)
        self.assertEqual(len(db.get_favorite_meals()), 0)

        self.assertTrue(db.toggle_favorite("Dahl lentilles"))
        self.assertEqual(len(db.get_favorite_meals()), 1)
        self.assertFalse(db.toggle_favorite("Dahl lentilles"))
        self.assertEqual(len(db.get_favorite_meals()), 0)

        db.set_profile_field("dislikes", "saumon, brocoli")
        self.assertEqual(db.get_profile()["dislikes"], "saumon, brocoli")

        stats = db.get_price_stats()
        self.assertEqual(stats["total"], 0)

    def test_delete_price(self):
        db = RepasDB(":memory:")
        db.upsert_price("Raviolis bolognaise", "leclerc", 1.89, "ticket", "400g")
        db.upsert_price("Raviolis bolognaise", "monoprix", 2.49, "ticket", "400g")
        db.upsert_price("Raviolis fromage", "leclerc", 2.10, "ticket", "400g")

        # Ambiguïté ("raviolis" matche 2 produits différents chez Leclerc) -> ne supprime rien
        self.assertEqual(db.delete_price("raviolis", store="leclerc"), 0)
        self.assertEqual(db.get_price_stats()["total"], 3)

        # Correspondance exacte limitée à un magasin
        self.assertEqual(db.delete_price("Raviolis bolognaise", store="leclerc"), 1)
        self.assertIsNone(db.find_best_price("Raviolis bolognaise", "leclerc"))
        self.assertIsNotNone(db.find_best_price("Raviolis bolognaise", "monoprix"))

        # Sous-chaîne unique restante ("fromage") -> suppression réussie
        self.assertEqual(db.delete_price("fromage"), 1)
        self.assertEqual(db.get_price_stats()["total"], 1)


class TestOpenPricesClient(unittest.TestCase):
    def test_infer_department(self):
        self.assertEqual(infer_department("Filets de poulet fermier"), "Boucherie & Volaille")
        self.assertEqual(infer_department("Pavés de saumon"), "Poissonnerie")
        self.assertEqual(infer_department("Courgettes bio"), "Fruits & Légumes")
        self.assertEqual(infer_department("Mozzarella di Bufala"), "Crèmerie & Fromages")
        self.assertEqual(infer_department("Lentilles corail"), "Épicerie salée")

    def test_fetch_local_plus_national_fallback_priority(self):
        requests_seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_seen.append(request)
            if request.url.path.endswith("/locations"):
                self.assertIn("osm_name__like", request.url.params)
                self.assertIn("osm_address_city__like", request.url.params)
                self.assertEqual(request.url.params.get("osm_address_country__like"), "France")
                return httpx.Response(200, json={
                    "items": [{"id": 42, "osm_name": "E.Leclerc", "osm_address_city": "Nantes", "price_count": 500}]
                })
            if request.url.params.get("location_id") == "42":
                return httpx.Response(200, json={
                    "items": [
                        {
                            "product": {"product_name": "Courgettes", "product_quantity": 1, "product_quantity_unit": "kg"},
                            "price": 1.89,
                            "date": "2026-12-20",
                        }
                    ]
                })
            if request.url.params.get("location__osm_name__like") == "Leclerc":
                return httpx.Response(200, json={
                    "items": [
                        {
                            "product": {"product_name": "Courgettes", "product_quantity": 1, "product_quantity_unit": "kg"},
                            "price": 2.99,  # Ne doit PAS écraser le prix local 1.89 €
                            "date": "2026-12-21",
                        },
                        {
                            "product": {"product_name": "Lentilles corail", "product_quantity": 500, "product_quantity_unit": "g"},
                            "price": 1.45,
                            "date": "2026-12-21",
                        },
                    ]
                })
            return httpx.Response(404, json={})

        transport = httpx.MockTransport(handler)
        with httpx.Client(transport=transport) as http_client:
            op = OpenPricesClient(client=http_client)
            db = RepasDB(":memory:")
            db.set_profile_field("leclerc_city", "Nantes")
            items, loc = op.fetch_store_prices("leclerc", city="Nantes")

            self.assertEqual(loc["id"], 42)
            by_name = {i["display_name"]: i for i in items}
            self.assertAlmostEqual(by_name["Courgettes"]["price"], 1.89)
            self.assertAlmostEqual(by_name["Lentilles corail"]["price"], 1.45)

    def test_sync_all_stores_handles_network_errors(self):
        def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("No internet", request=request)

        with httpx.Client(transport=httpx.MockTransport(failing_handler)) as http_client:
            op = OpenPricesClient(client=http_client)
            db = RepasDB(":memory:")
            summary = op.sync_all_stores(db)
            self.assertEqual(summary["synced"]["leclerc"], 0)
            self.assertEqual(summary["synced"]["monoprix"], 0)
            self.assertEqual(len(summary["errors"]), 2)


class TestVisionParser(unittest.TestCase):
    def test_parse_ticket_and_filter_zero_prices(self):
        fake_client = _FakeGeminiClient([{
            "doc_type": "ticket",
            "store": "leclerc",
            "observed_date": "2026-12-28",
            "promo_expires_at": "",
            "items": [
                {"name": "Filets de poulet", "price": 5.49, "unit_quantity": "500g", "department": "Boucherie & Volaille", "promo_details": ""},
                {"name": "Sac caisse", "price": 0.0, "unit_quantity": "", "department": "Autres", "promo_details": ""},
            ],
            "summary": "Ticket E.Leclerc",
        }])
        parser = VisionParser(api_key="fake", client=fake_client)
        res = parser.parse_image(b"\x89PNGfake", "image/png", hint="courses leclerc")
        self.assertEqual(res.doc_type, "ticket")
        self.assertEqual(res.store, "leclerc")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].name, "Filets de poulet")
        self.assertEqual(res.promo_expires_at, "")

    def test_parse_promo_assigns_default_expiry(self):
        fake_client = _FakeGeminiClient([{
            "doc_type": "promo",
            "store": "monoprix",
            "observed_date": "",
            "promo_expires_at": "",
            "items": [
                {"name": "Mozzarella", "price": 1.99, "unit_quantity": "125g", "department": "Crèmerie & Fromages", "promo_details": "-30%"},
            ],
            "summary": "Catalogue promo",
        }])
        parser = VisionParser(api_key="fake", client=fake_client)
        res = parser.parse_image(b"fake", "image/jpeg")
        self.assertEqual(res.doc_type, "promo")
        self.assertTrue(len(res.promo_expires_at) == 10)

    def test_requires_api_key(self):
        parser = VisionParser(api_key="", client=None)
        with self.assertRaises(RuntimeError):
            parser.parse_image(b"fake", "image/jpeg")

    def test_parse_multi_quantity_divides_line_total(self):
        # Simule le bug réel : Gemini a mis 3.78 dans price ET dans line_total malgré quantity_bought=2
        fake_client = _FakeGeminiClient([{
            "doc_type": "ticket",
            "store": "leclerc",
            "observed_date": "2026-12-28",
            "promo_expires_at": "",
            "items": [
                {
                    "name": "Raviolis 400g",
                    "price": 3.78,
                    "quantity_bought": 2,
                    "line_total": 3.78,
                    "unit_quantity": "400g",
                    "department": "Épicerie salée",
                    "promo_details": "",
                }
            ],
            "summary": "Ticket avec x2",
        }])
        parser = VisionParser(api_key="fake", client=fake_client)
        res = parser.parse_image(b"fake", "image/jpeg")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].quantity_bought, 2)
        self.assertAlmostEqual(res.items[0].price, 1.89)
        self.assertAlmostEqual(res.items[0].line_total, 3.78)

    def test_parse_pdf_document(self):
        fake_client = _FakeGeminiClient([{
            "doc_type": "ticket",
            "store": "monoprix",
            "observed_date": "2026-12-28",
            "promo_expires_at": "",
            "items": [
                {
                    "name": "Courgettes",
                    "price": 2.40,
                    "quantity_bought": 1,
                    "line_total": 2.40,
                    "unit_quantity": "1kg",
                    "department": "Fruits & Légumes",
                    "promo_details": "",
                }
            ],
            "summary": "E-ticket PDF",
        }])
        parser = VisionParser(api_key="fake", client=fake_client)
        res = parser.parse_document(b"%PDF-1.4 fake", "application/pdf")
        self.assertEqual(res.doc_type, "ticket")
        self.assertEqual(res.store, "monoprix")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(fake_client.calls[0]["contents"][0].inline_data.mime_type, "application/pdf")


class TestMealPlannerV2(unittest.TestCase):
    def _sample_gemini_plan(self, cost: float = 3.0) -> dict:
        return {
            "start_day": "Mercredi soir",
            "schedule": [
                {
                    "day": "Mercredi soir",
                    "meal_type": "Dîner",
                    "dish_title": "Poulet citron courgettes & riz",
                    "is_cooked": True,
                    "notes": "Double portion",
                    "prep_time_min": 12,
                    "utensils": "1 poêle",
                    "balanced_summary": "Poulet • Courgettes • Riz",
                    "recipe_ingredients": ["Filets de poulet — 250g", "Courgettes — 2 pièces", "Riz basmati — 150g"],
                    "recipe_steps": ["Cuire le riz.", "Dorer le poulet.", "Ajouter les courgettes."],
                    "cost_per_portion_eur": cost,
                },
                {
                    "day": "Jeudi midi",
                    "meal_type": "Déjeuner",
                    "dish_title": "Tupperware : Poulet citron courgettes & riz",
                    "is_cooked": False,
                    "tupperware_origin": "Mercredi soir",
                    "notes": "Réchauffer 2 min",
                    "prep_time_min": 0,
                    "cost_per_portion_eur": cost,
                },
            ],
            "preparations": [
                {
                    "slot_name": "Préparation 1",
                    "recipe_title": "Poulet citron courgettes & riz",
                    "portions": 2,
                    "dinner_day": "Mercredi soir",
                    "lunch_day": "Jeudi midi",
                    "is_weekend_item": False,
                }
            ],
            "shopping_list": [
                {"name": "Filets de poulet", "department": "Boucherie & Volaille", "quantity": "250g", "estimated_price": 4.0},
                {"name": "Courgettes", "department": "Fruits & Légumes", "quantity": "2 pièces", "estimated_price": 2.0},
                {"name": "Riz basmati", "department": "Épicerie salée", "quantity": "150g", "estimated_price": 1.5},
                {"name": "Sauce soja", "department": "Épicerie salée", "quantity": "1 bouteille", "estimated_price": 2.5},
            ],
            "weekend_items_used": [],
            "pantry_staples_used": ["Riz basmati"],
        }

    def test_fallback_flags_and_dynamic_schedule(self):
        db = RepasDB(":memory:")
        planner = MealPlanner(db=db, api_key="", client=None)

        plan_wed = planner.build_plan("rien", current_date=datetime(2026, 10, 7))
        self.assertTrue(plan_wed.used_fallback)
        self.assertTrue(bool(plan_wed.fallback_reason))
        self.assertEqual([s.day for s in plan_wed.schedule], ["Mercredi soir", "Jeudi midi", "Jeudi soir", "Vendredi midi"])
        for slot in plan_wed.schedule:
            if slot.is_cooked:
                self.assertTrue(slot.balanced_summary)

        plan_thu = planner.build_plan("rien", current_date=datetime(2026, 10, 8))
        self.assertEqual([s.day for s in plan_thu.schedule], ["Jeudi soir", "Vendredi midi"])

    def test_profile_dislikes_and_history_avoided_in_fallback(self):
        db = RepasDB(":memory:")
        db.set_profile_field("dislikes", "poulet, thon")
        db.add_meal_history("Dahl express de lentilles corail, épinards & lait de coco (sur riz)")
        planner = MealPlanner(db=db, api_key="", client=None)

        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 8))
        title = plan.schedule[0].dish_title.lower()
        self.assertNotIn("poulet", title)
        self.assertNotIn("thon", title)
        self.assertNotIn("dahl", title)

    def test_gemini_enrichment_pantry_filter_and_store_comparison(self):
        db = RepasDB(":memory:")
        db.add_pantry_item("Sauce soja", "Sauces")
        db.upsert_price("Filets de poulet", "leclerc", 3.50, "ticket", "250g", "Boucherie & Volaille")
        db.upsert_price("Filets de poulet", "monoprix", 5.20, "open_prices", "250g", "Boucherie & Volaille")
        db.upsert_price("Courgettes", "leclerc", 1.50, "promo", "2 pièces", "Fruits & Légumes", promo_details="-20%")
        db.upsert_price("Courgettes", "monoprix", 2.40, "ticket", "2 pièces", "Fruits & Légumes")

        fake_client = _FakeGeminiClient([self._sample_gemini_plan(cost=3.0)])
        planner = MealPlanner(db=db, api_key="fake", client=fake_client)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 7))

        self.assertFalse(plan.used_fallback)
        names = [i.name for i in plan.shopping_list]
        self.assertNotIn("Riz basmati", names)
        self.assertNotIn("Sauce soja", names)
        self.assertAlmostEqual(plan.comparison.leclerc_total, 5.00)
        self.assertAlmostEqual(plan.comparison.monoprix_total, 7.60)
        self.assertEqual(plan.comparison.recommended_store, "leclerc")
        self.assertEqual(plan.comparison.leclerc_real_count, 2)
        self.assertEqual(plan.selected_store, "leclerc")

        # Force Monoprix depuis le texte
        fake_client2 = _FakeGeminiClient([self._sample_gemini_plan(cost=3.0)])
        planner2 = MealPlanner(db=db, api_key="fake", client=fake_client2)
        plan_mon = planner2.build_plan("pour monoprix", current_date=datetime(2026, 10, 7))
        self.assertEqual(plan_mon.selected_store, "monoprix")
        self.assertAlmostEqual(plan_mon.total_estimated_price, 7.60)

    def test_budget_retry_triggered(self):
        db = RepasDB(":memory:")
        fake_client = _FakeGeminiClient([
            self._sample_gemini_plan(cost=6.5),
            self._sample_gemini_plan(cost=3.2),
        ])
        planner = MealPlanner(db=db, api_key="fake", client=fake_client)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 7))
        self.assertEqual(len(fake_client.calls), 2)
        self.assertAlmostEqual(plan.schedule[0].cost_per_portion, 3.2)

    def test_swap_day_preserves_other_days(self):
        db = RepasDB(":memory:")
        planner = MealPlanner(db=db, api_key="", client=None)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 7))
        thu_before = next(s.dish_title for s in plan.schedule if s.day == "Jeudi soir")
        wed_before = next(s.dish_title for s in plan.schedule if s.day == "Mercredi soir")

        swapped = planner.swap_day(plan, "Mercredi soir", reason="sans poulet")
        thu_after = next(s.dish_title for s in swapped.schedule if s.day == "Jeudi soir")
        wed_after = next(s.dish_title for s in swapped.schedule if s.day == "Mercredi soir")

        self.assertEqual(thu_before, thu_after)
        self.assertNotEqual(wed_before, wed_after)
        self.assertNotIn("poulet", wed_after.lower())


class TestBotFormatting(unittest.TestCase):
    def test_intro_embed_fallback_warning(self):
        db = RepasDB(":memory:")
        planner = MealPlanner(db=db, api_key="", client=None)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 8))
        embed = bot.create_intro_embed(plan)
        field_names = [f.name for f in embed.fields]
        self.assertTrue(any("secours" in n.lower() for n in field_names))

        plan.used_fallback = False
        embed_ok = bot.create_intro_embed(plan)
        self.assertFalse(any("secours" in f.name.lower() for f in embed_ok.fields))

    def test_shopping_embed_badges_and_comparison(self):
        db = RepasDB(":memory:")
        db.upsert_price("Filets de poulet", "leclerc", 3.50, "ticket", "250g", "Boucherie & Volaille")
        db.upsert_price("Courgettes", "leclerc", 1.50, "promo", "2 pièces", "Fruits & Légumes", promo_details="-20%")
        db.upsert_price("Crème fraîche", "leclerc", 1.10, "open_prices", "10cl", "Crèmerie & Fromages")

        planner = MealPlanner(db=db, api_key="", client=None)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 8))
        embed = bot.create_shopping_embed(plan, store="leclerc")
        self.assertIn("E.Leclerc", embed.description)
        self.assertIn("Monoprix", embed.description)
        full_text = "\n".join(f.value for f in embed.fields)
        self.assertIn("Ticket", full_text)
        self.assertIn("Promo", full_text)
        self.assertIn("Open Prices", full_text)

    def test_daily_embeds_include_balance_and_receipt_preview(self):
        db = RepasDB(":memory:")
        planner = MealPlanner(db=db, api_key="", client=None)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 8))
        embeds = bot.create_daily_embeds(plan)
        self.assertEqual(len(embeds), 1)
        self.assertIn("🥗", embeds[0].fields[0].value)

        parsed = ImageParseResultSchema(
            doc_type="ticket",
            store="leclerc",
            observed_date="2026-12-28",
            items=[ParsedPriceItemSchema(name="Poulet", price=5.0, unit_quantity="500g", department="Boucherie & Volaille")],
            summary="Ticket du jour",
        )
        prev = bot.create_receipt_preview_embed(parsed)
        self.assertIn("5.00 €", prev.fields[-1].value)

    def test_chunk_lines_respects_limit(self):
        chunks = bot._chunk_lines(["a" * 400, "b" * 400, "c" * 400], limit=900)
        self.assertEqual(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(len(ch), 900)

    def test_receipt_preview_multi_quantity(self):
        parsed = ImageParseResultSchema(
            doc_type="ticket",
            store="leclerc",
            observed_date="2026-12-28",
            items=[
                ParsedPriceItemSchema(
                    name="Raviolis",
                    price=1.89,
                    quantity_bought=2,
                    line_total=3.78,
                    unit_quantity="400g",
                    department="Épicerie salée",
                )
            ],
            summary="Ticket avec lot",
        )
        embed = bot.create_receipt_preview_embed(parsed)
        articles_text = embed.fields[0].value
        self.assertIn("1.89 € / unité", articles_text)
        self.assertIn("×2", articles_text)
        self.assertIn("3.78 €", embed.fields[-1].value)


class TestGoogleTasksClient(unittest.TestCase):
    def test_unconfigured_raises(self):
        gt = GoogleTasksClient(client_id="", client_secret="", refresh_token="")
        self.assertFalse(gt.is_configured)
        db = RepasDB(":memory:")
        plan = MealPlanner(db=db, api_key="", client=None).build_plan("rien", current_date=datetime(2026, 10, 8))
        with self.assertRaises(RuntimeError):
            gt.sync_plan(plan)

    def test_sync_plan_creates_list_clears_and_pushes_tasks(self):
        calls: list[tuple[str, str, dict | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            ct = request.headers.get("content-type", "")
            body = json.loads(request.content.decode()) if (request.content and "json" in ct) else None
            calls.append((request.method, request.url.path, body))
            if request.url.path == "/token":
                return httpx.Response(200, json={"access_token": "tok_123"})
            if request.method == "GET" and request.url.path == "/tasks/v1/users/@me/lists":
                return httpx.Response(200, json={"items": [{"id": "list_1", "title": "🛒 Courses MealOps"}]})
            if request.method == "GET" and request.url.path == "/tasks/v1/lists/list_1/tasks":
                return httpx.Response(200, json={"items": [{"id": "old_1", "title": "Ancien article"}]})
            if request.method == "DELETE" and request.url.path == "/tasks/v1/lists/list_1/tasks/old_1":
                return httpx.Response(204)
            if request.method == "POST" and request.url.path == "/tasks/v1/lists/list_1/tasks":
                return httpx.Response(200, json={"id": "new_task", "title": body["title"]})
            return httpx.Response(404, json={})

        db = RepasDB(":memory:")
        plan = MealPlanner(db=db, api_key="", client=None).build_plan("rien", current_date=datetime(2026, 10, 8))

        with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
            gt = GoogleTasksClient(
                client_id="cid",
                client_secret="csec",
                refresh_token="rtok",
                http_client=http_client,
            )
            res = gt.sync_plan(plan)

        self.assertEqual(res["tasklist_id"], "list_1")
        self.assertEqual(res["deleted_previous"], 1)
        self.assertEqual(res["tasks_created"], len(plan.shopping_list) + 1)

        posted_titles = [b["title"] for m, p, b in calls if m == "POST" and p.endswith("/tasks")]
        self.assertTrue(posted_titles[-1].startswith("🍱 Menu"))


class TestMultiChannelAndFanny(unittest.TestCase):
    def test_legacy_v2_migration_preserves_all_data(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "repas.db")
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE prices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_key TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    store TEXT NOT NULL,
                    price REAL NOT NULL,
                    unit_quantity TEXT DEFAULT '',
                    department TEXT DEFAULT 'Épicerie salée',
                    source TEXT NOT NULL,
                    promo_details TEXT DEFAULT '',
                    observed_at TEXT NOT NULL,
                    expires_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(product_key, store, source)
                );
                INSERT INTO prices (product_key, display_name, store, price, source, observed_at, created_at)
                VALUES ('poulet', 'Poulet', 'leclerc', 5.50, 'ticket', '2026-12-28', '2026-12-28T10:00:00');

                CREATE TABLE profile (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO profile VALUES ('leclerc_city', 'Niort');
                INSERT INTO profile VALUES ('pantry_seeded', '1');

                CREATE TABLE pantry (item_key TEXT PRIMARY KEY, display_name TEXT NOT NULL, category TEXT DEFAULT 'Placard');
                INSERT INTO pantry VALUES ('riz basmati', 'Riz basmati', 'Féculents');

                CREATE TABLE meal_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dish_title TEXT NOT NULL,
                    normalized_title TEXT NOT NULL,
                    cooked_date TEXT NOT NULL,
                    day_label TEXT DEFAULT '',
                    cost_per_portion REAL DEFAULT 0.0,
                    is_favorite INTEGER DEFAULT 0,
                    ingredients_json TEXT DEFAULT '[]',
                    steps_json TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                INSERT INTO meal_history (dish_title, normalized_title, cooked_date, created_at)
                VALUES ('Poulet curry', 'poulet curry', '2026-12-28', '2026-12-28T10:00:00');
                """
            )
            conn.commit()
            conn.close()

            db = RepasDB(db_path, default_channel_id="111")
            self.assertEqual(db.get_price_stats()["total"], 1)
            self.assertEqual(db.get_profile("111")["leclerc_city"], "Niort")
            self.assertEqual([p["display_name"] for p in db.get_pantry("111")], ["Riz basmati"])
            self.assertEqual(len(db.get_recent_meals(days=30, channel_id="111")), 1)

            # Nouveau salon Fanny totalement isolé mais partageant les prix
            db.ensure_channel_initialized("222", preset="fanny")
            self.assertEqual(db.get_profile("222")["meal_mode"], "dinner_only")
            self.assertEqual(db.get_profile("222")["google_tasks_enabled"], "false")
            self.assertEqual(len(db.get_recent_meals(days=30, channel_id="222")), 0)
            self.assertIsNotNone(db.find_best_price("poulet", "leclerc"))

            # get_store_sync_targets retrouve la ville configurée chez Bastien
            targets = db.get_store_sync_targets()
            self.assertEqual(targets["leclerc"][0], "111")
            self.assertEqual(targets["leclerc"][1], "Niort")

    def test_fanny_dinner_only_gluten_free_and_optional_lunch(self):
        db = RepasDB(":memory:", default_channel_id="bastien")
        db.ensure_channel_initialized("fanny", preset="fanny")

        planner = MealPlanner(db=db, channel_id="fanny", api_key="", client=None)
        plan = planner.build_plan("rien", current_date=datetime(2026, 10, 5))

        # 4 dîners uniquement, aucun déjeuner
        self.assertEqual(
            [s.day for s in plan.schedule],
            ["Lundi soir", "Mardi soir", "Mercredi soir", "Jeudi soir"],
        )
        for s in plan.schedule:
            self.assertEqual(s.portions, 1)
            self.assertGreater(s.estimated_kcal, 0)
            self.assertNotIn("penne", s.dish_title.lower())
            self.assertNotIn("pâtes", s.dish_title.lower())

        # Embeds quotidiens : 4 cartes avec kcal et "1 portion"
        embeds = bot.create_daily_embeds(plan)
        self.assertEqual(len(embeds), 4)
        self.assertIn("kcal", embeds[0].fields[0].value)
        self.assertIn("1 portion", embeds[0].fields[1].name)

        # Demande ponctuelle de mercredi midi -> uniquement mercredi midi ajouté + mardi soir à 2 portions
        plan_with_lunch = planner.build_plan("avec mercredi midi", current_date=datetime(2026, 10, 5))
        days = [s.day for s in plan_with_lunch.schedule]
        self.assertIn("Mercredi midi", days)
        self.assertNotIn("Mardi midi", days)
        self.assertNotIn("Jeudi midi", days)
        self.assertNotIn("Vendredi midi", days)
        tue_slot = next(s for s in plan_with_lunch.schedule if s.day == "Mardi soir")
        self.assertEqual(tue_slot.portions, 2)

        # swap_day en mode dinner_only ne crée pas de déjeuner
        swapped = planner.swap_day(plan, "Mardi soir", reason="sans poulet")
        self.assertEqual(
            [s.day for s in swapped.schedule],
            ["Lundi soir", "Mardi soir", "Mercredi soir", "Jeudi soir"],
        )
        self.assertNotIn("poulet", swapped.schedule[1].dish_title.lower())

    def test_channel_isolation_pantry_and_history(self):
        db = RepasDB(":memory:", default_channel_id="bastien")
        db.ensure_channel_initialized("fanny", preset="fanny")

        db.add_pantry_item("Sauce soja", "Sauces", channel_id="bastien")
        bastien_pantry = [p["display_name"] for p in db.get_pantry("bastien")]
        fanny_pantry = [p["display_name"] for p in db.get_pantry("fanny")]
        self.assertIn("Sauce soja", bastien_pantry)
        self.assertNotIn("Sauce soja", fanny_pantry)

        db.add_meal_history("Pâtes bolo", channel_id="bastien")
        self.assertEqual(len(db.get_recent_meals(channel_id="bastien")), 1)
        self.assertEqual(len(db.get_recent_meals(channel_id="fanny")), 0)


if __name__ == "__main__":
    unittest.main()
