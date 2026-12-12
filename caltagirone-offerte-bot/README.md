# Radar Occasioni Volantini — Caltagirone (CAP 95041)

Sistema automatizzato a costo zero per scansionare giornalmente i volantini di **ARD Discount, MD, Decò e SuperConveniente** a Caltagirone, filtrare le false offerte tramite prezzo unitario (€/kg, €/L, €/lavaggio) e inviare segnalazioni su Telegram + Dashboard Web.

## Struttura del Progetto
- `main.py`: Motore di raccolta volantini, estrazione multimodale con **Gemini 2.5 Flash**, database storico SQLite, aggregazione schede multi-supermercato e notifiche Telegram.
- `thresholds.json`: File di configurazione con i marchi di pasta accettati e le soglie massime di prezzo unitario per far scattare l'alert.
- `docs/index.html`: Dashboard Web responsive con filtro "Giro Spesa" per supermercato, ricerca rapida e lista della spesa esportabile.
- `.github/workflows/daily_scan.yml`: Automazione GitHub Actions schedulata ogni mattina alle 07:00.

## Setup Rapido (5 Minuti)
1. Crea un repository privato o pubblico su GitHub e carica tutti i file di questa cartella.
2. Ottieni una chiave gratuita su **Google AI Studio** (`GEMINI_API_KEY`).
3. Crea un bot con `@BotFather` su Telegram (`TELEGRAM_BOT_TOKEN`), aggiungilo come amministratore al tuo canale Telegram e recupera l'ID del canale (`TELEGRAM_CHAT_ID`, es. `-1001234567890`).
4. Su GitHub vai in **Settings -> Secrets and variables -> Actions** e aggiungi i 3 secrets:
   - `GEMINI_API_KEY`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
5. Attiva **GitHub Pages** (Settings -> Pages -> Source: `Deploy from a branch` -> Branch `main` / cartella `/docs`) per avere la tua Dashboard Web sempre online sul telefono.
6. Vai nella tab **Actions** di GitHub e clicca su **Run workflow** per avviare subito la prima scansione manuale.
