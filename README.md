# 🍱 MealOps V2 — Bot Discord Repas & Prix Réels (E.Leclerc & Monoprix)

Assistant d'organisation des repas étudiants et d'optimisation des courses conçu pour tourner **24/7 sur un NAS via Docker Compose**.

---

## 🎯 Ce qui change en V2

- **Zéro faux catalogue :** l'ancien `monoprix_client.py` (et ses fausses promos en dur) a été supprimé.
- **Vrais prix E.Leclerc & Monoprix** stockés dans une base **SQLite persistante** (`data/repas.db`, volume Docker nommé `repas_data`) :
  1. `🧾 Ticket` — **Photos ou PDF d'e-tickets de caisse** envoyés directement dans Discord (Gemini Vision, gestion auto des `x2`, aperçu + bouton `✏️ Corriger un prix` avant sauvegarde).
  2. `🏷️ Promo` — **Photos ou PDF de prospectus / étiquettes promos** (avec expiration automatique).
  3. `🌐 Open Prices` — **API publique OpenFoodFacts Open Prices** (magasin local via ta ville si renseignée, sinon repli enseigne France), synchronisée automatiquement chaque semaine.
  4. `~ Estimé` — estimation explicitement marquée quand un produit n'est dans aucune source réelle.
- **Comparateur 1 magasin par course :** affiche le panier estimé **E.Leclerc vs Monoprix** (avec le nombre de prix réels sur chaque total) et permet de basculer d'un clic.
- **Mémoire culinaire légère (SQLite) :**
  - **Historique des repas** (évite de répéter les mêmes plats sur 3 semaines) + **favoris**.
  - **Profil fixe** : matériel de cuisine, temps max, budget max/portion, aliments bannis/allergies, préférences, villes des magasins.
  - **Placard configurable** : remplace la liste riz/pâtes codée en dur.
- **Équilibre alimentaire & Tupperware ×2 :** chaque dîner cuisiné comprend **1 protéine + 1 légume + 1 féculent**, cuisiné en double portion (0 min de cuisine le midi), ≤ 4 €/repas par défaut.
- **Alerte honnête :** si Gemini est indisponible et que le bot bascule sur le catalogue local, un bandeau `⚠️ Mode secours local activé` s'affiche explicitement.

---

## 📁 Architecture du Projet

```text
repas_agent/
├── bot.py                 # Bot Discord hybride (messages, photos, boutons, Slash, tâches 24/7)
├── meal_planner.py        # Moteur Gemini 2.5 Flash + comparateur Leclerc/Monoprix + swap_day
├── database.py            # Couche SQLite persistante (prices, meal_history, profile, pantry)
├── open_prices_client.py  # Client API Open Food Facts Open Prices
├── vision_parser.py       # Parseur Gemini Vision pour tickets de caisse & prospectus promos
├── google_tasks_client.py # Synchronisation optionnelle vers Google Tasks (Option 1)
├── setup_google_tasks.py  # Assistant OAuth2 local (1 seule fois) pour obtenir le refresh_token
├── test_system.py         # Suite de tests unitaires V2 (100% isolée, sans réseau)
├── Dockerfile             # Image Python 3.11-slim non-root (TZ=Europe/Paris)
├── docker-compose.yml     # Volume nommé repas_data:/app/data + restart: unless-stopped
├── requirements.txt       # Dépendances Python
└── .env.example           # Gabarit des variables d'environnement
```

---

## 💬 Utilisation dans Discord

Le bot écoute dans le salon configuré (`DISCORD_CHANNEL_ID`).

### Interactions directes
- **Message libre** : `Ce week-end j'ai : 1 part de quiche, 4 œufs, des courgettes`
- **Photo ou PDF de ticket / prospectus** : dépose le fichier (image ou PDF jusqu'à 20 Mo) directement dans le salon → aperçu des lignes détectées (avec prix unitaire recalculé automatiquement sur les `x2`, `2 x 1,89`, `QTE 2`) → bouton `✏️ Corriger un prix` si besoin (ou `0` pour retirer la ligne) → clic sur **Enregistrer (E.Leclerc)** ou **Enregistrer (Monoprix)**.

### Boutons sur le planning généré
- `🔄 Changer un jour` — remplace un seul soir (et son tupperware du lendemain) avec motif optionnel et recalcule la liste de courses.
- `🏪 Voir Monoprix / Voir E.Leclerc` — bascule l'affichage du panier sur l'autre enseigne.
- `✅ Valider le planning` — enregistre les plats dans l'historique (anti-répétition) et synchronise automatiquement le menu + les articles dans **Google Tasks** (`🛒 Courses MealOps`) si configuré.
- `⭐ Favori` — ajoute/retire un plat de tes favoris.

### Commandes Slash
- `/planning <inventaire> [magasin: auto|leclerc|monoprix]`
- `/placard voir | ajouter | retirer`
- `/profil voir | definir` *(matériel, temps max, budget max, bannis, préférences, villes Leclerc/Monoprix, rappel dimanche)*
- `/prix chercher | ajouter | supprimer | synchro | stats`
- `/historique`
- `/aide`

### Tâches automatiques 24/7
- **Dimanche à 19h00 (`Europe/Paris`)** : rappel automatique demandant tes restes du week-end (réponds directement au message pour générer le planning).
- **Toutes les semaines** : synchronisation automatique des prix Open Prices et purge des promos expirées.

---

## 🚀 Installation locale & Tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Renseigne DISCORD_TOKEN, DISCORD_CHANNEL_ID et GEMINI_API_KEY dans .env

# Lancer la suite de tests unitaires V2
python -m unittest discover -p "test_*.py" -v

# Démarrer le bot en local
python bot.py
```

---

## 🐳 Déploiement 24/7 sur NAS (UGREEN UGOS Pro / Docker Compose)

La base SQLite est stockée dans le **volume Docker nommé `repas_data`** monté sur `/app/data` : elle survit aux redémarrages, aux mises à jour de l'image **et** au remplacement du dossier de code.

### Première installation (SSH)

```bash
ssh <utilisateur>@100.90.178.48
cd /volume1/docker
curl -L https://github.com/bastienpoissonnet-png/repas_agent/archive/refs/heads/main.tar.gz | tar -xz
mv repas_agent-main repas_agent
cd repas_agent
cp .env.example .env && nano .env
sudo docker compose up -d --build
```

### Mise à jour vers la V2 (en gardant ton `.env` et tes données)

```bash
cd /volume1/docker/repas_agent
cp .env /tmp/repas_agent.env.bak
curl -L https://github.com/bastienpoissonnet-png/repas_agent/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1
cp /tmp/repas_agent.env.bak .env && rm /tmp/repas_agent.env.bak
sudo docker compose up -d --build
sudo docker compose logs -f
```

### Premiers réglages dans Discord après déploiement
1. `/profil definir` avec `ville_leclerc`, `ville_monoprix`, ton `materiel` et tes `bannis`.
2. `/prix synchro` pour pré-remplir ta base avec les prix Open Prices récents (puis envoie une photo de ticket à chaque passage en caisse).

### Optionnel : mode multi-salons (profils isolés, prix partagés)
Un seul conteneur peut gérer plusieurs salons Discord :
- La table **`prices`** (tickets, promos, Open Prices) est **partagée** entre tous les salons.
- Les tables **`profile`**, **`pantry`** et **`meal_history`** sont **cloisonnées par `channel_id`**.
- Ajoute `FANNY_CHANNEL_ID=1587781450525180005` dans `.env` pour activer le salon de Fanny (pré-configuré en mode `dinner_only` lundi soir → jeudi soir, limiter le gluten, riche en fer + vitamine C, déficit calorique avec kcal, Google Tasks désactivé ; elle peut préciser `"avec mercredi midi"` si elle a besoin d'un tupperware ponctuel).
- Ajuste son budget à tout moment depuis son salon avec `/profil definir budget_max:...`.

### Optionnel : activer la synchronisation Google Tasks
1. Dans [Google Cloud Console](https://console.cloud.google.com/), active **Google Tasks API** (`tasks.googleapis.com`).
2. **Écran de consentement OAuth** : type *Externe*, mode *Test*, ajoute ton adresse `@gmail.com` dans *Utilisateurs tests*.
3. **Identifiants → ID client OAuth → Application de bureau**.
4. Lance une seule fois sur ton PC : `python setup_google_tasks.py` puis colle les 3 variables affichées dans le `.env` du NAS et redémarre (`sudo docker compose up -d --build`).

> ⚠️ **Ne lance jamais le bot en double** (PC + NAS avec le même `DISCORD_TOKEN`).
