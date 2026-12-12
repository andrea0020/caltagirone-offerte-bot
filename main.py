import os
import json
import re
import html
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, quote_plus
from datetime import datetime, date
from pathlib import Path
from typing import List, Optional, Tuple
import requests
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
DASHBOARD_URL = "https://andrea0020.github.io/caltagirone-offerte-bot/"
GEMINI_MODEL = "gemini-3.5-flash-lite"

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DOCS_DIR = BASE_DIR / "docs"
DB_PATH = DATA_DIR / "storico_prezzi.db"
IMG_CACHE_PATH = DATA_DIR / "immagini_cache.json"
THRESHOLDS_PATH = BASE_DIR / "thresholds.json"

with open(THRESHOLDS_PATH, "r", encoding="utf-8") as f:
    CONFIG = json.load(f)


class OffertaItem(BaseModel):
    categoria: str = Field(description="DISPENSA | PASTA | CASA | DOLCI | VINI | ALTRO")
    marca: str = Field(description="Marca del prodotto (es. Rummo, Barilla, Garofalo, Dash, Lavazza, Mulino Bianco)")
    prodotto: str = Field(description="Nome principale del prodotto (es. Pasta di Semola, Olio Extra Vergine di Oliva)")
    dettagli: Optional[str] = Field(default="", description="Specifiche su varianti, gusti, formati inclusi o caratteristiche")
    formato_valore: float = Field(description="Valore numerico del formato (es. 500 per 500g, 1 per 1L, 30 per 30 lavaggi)")
    formato_unita: str = Field(description="g | kg | ml | l | pz | lavaggi | rotoli")
    prezzo_promo: float = Field(description="Prezzo in offerta in euro")
    prezzo_pieno_visibile: Optional[float] = Field(default=None, description="Prezzo originale barrato se stampato sul volantino")
    prezzo_normale_mercato_stimato: Optional[float] = Field(default=None, description="Stima realistica del prezzo medio normale a scaffale in Italia per questo identico brand e formato")
    sconto_dichiarato_perc: Optional[int] = Field(default=None, description="Percentuale sconto se indicata sul volantino")
    nota_confezione: Optional[str] = Field(default="", description="Condizioni o note (es. bipacco, solo con app/carta fedeltà, max pezzi)")


class VolantinoEstratto(BaseModel):
    supermercato: str
    valido_dal: Optional[str] = None
    valido_fino: Optional[str] = None
    offerte: List[OffertaItem]


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS storico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chiave_prodotto TEXT,
            marca TEXT,
            prodotto TEXT,
            categoria TEXT,
            supermercato TEXT,
            prezzo_promo REAL,
            prezzo_unitario REAL,
            unita_base TEXT,
            data_rilevazione TEXT,
            valido_fino TEXT
        )
    """)
    conn.commit()
    return conn


def carica_cache_immagini() -> dict:
    if IMG_CACHE_PATH.exists():
        try:
            with open(IMG_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def salva_cache_immagini(cache: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(IMG_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def _fetch_singola_immagine(task: Tuple[str, str, str, str]) -> Tuple[str, str]:
    chiave_img, marca, prodotto, categoria = task
    query_enc = quote_plus(f"{marca} {prodotto}".strip())
    dominio = "world.openproductsfacts.org" if categoria.upper() == "CASA" else "world.openfoodfacts.org"
    url = f"https://{dominio}/cgi/search.pl?search_terms={query_enc}&search_simple=1&action=process&json=1&page_size=4"
    try:
        r = requests.get(url, headers={"User-Agent": "RadarOfferteCaltagirone/1.0"}, timeout=3.5)
        if r.status_code == 200:
            for p in r.json().get("products", []):
                candidate = p.get("image_front_url") or p.get("image_front_small_url") or p.get("image_url") or ""
                if candidate.startswith("http"):
                    return chiave_img, candidate
    except Exception:
        pass
    return chiave_img, ""


def popola_immagini_in_parallelo(schede: List[dict], cache: dict):
    da_cercare = {}
    for s in schede:
        chiave_img = re.sub(r"[^a-z0-9]", "_", f"{s['marca']}_{s['prodotto']}".lower()).strip("_")
        s["_chiave_img"] = chiave_img
        if chiave_img not in cache and chiave_img not in da_cercare and len(da_cercare) < 30:
            da_cercare[chiave_img] = (chiave_img, s["marca"], s["prodotto"], s["categoria"])

    if da_cercare:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for k, url in pool.map(_fetch_singola_immagine, da_cercare.values()):
                cache[k] = url

    for s in schede:
        k = s.pop("_chiave_img", "")
        s["immagine_url"] = cache.get(k, "")


def calcola_prezzo_unitario(valore: float, unita: str, prezzo: float):
    u = unita.lower().strip()
    if valore <= 0:
        return prezzo, u
    if u == "g":
        return round(prezzo / (valore / 1000.0), 2), "kg"
    if u == "kg":
        return round(prezzo / valore, 2), "kg"
    if u == "ml":
        return round(prezzo / (valore / 1000.0), 2), "l"
    if u == "l":
        return round(prezzo / valore, 2), "l"
    return round(prezzo / valore, 2), u


def genera_chiave_normalizzata(marca: str, prodotto: str, valore: float, unita: str, prezzo: float) -> str:
    m = re.sub(r"[^a-z0-9]", "", marca.lower())
    parole = [w for w in re.sub(r"[^a-z0-9\s]", "", prodotto.lower()).split() if len(w) > 2][:3]
    p_slug = "_".join(sorted(parole))
    val_norm = int(round(valore))
    prezzo_cent = int(round(prezzo * 100))
    return f"{m}_{p_slug}_{val_norm}{unita.lower()}_{prezzo_cent}"


def calcola_sconto_reale(item: OffertaItem) -> int:
    sconti = []
    if item.sconto_dichiarato_perc and 0 < item.sconto_dichiarato_perc < 90:
        sconti.append(item.sconto_dichiarato_perc)
    if item.prezzo_pieno_visibile and item.prezzo_pieno_visibile > item.prezzo_promo:
        sconti.append(round((1 - item.prezzo_promo / item.prezzo_pieno_visibile) * 100))
    if item.prezzo_normale_mercato_stimato and item.prezzo_normale_mercato_stimato > item.prezzo_promo:
        sconti.append(round((1 - item.prezzo_promo / item.prezzo_normale_mercato_stimato) * 100))
    return max(sconti) if sconti else 0


def valuta_convenienza(item: OffertaItem, prezzo_unit: float, unita_base: str, conn: sqlite3.Connection):
    marca_low = item.marca.lower().strip()
    prod_low = item.prodotto.lower().strip()
    cat = item.categoria.upper().strip()
    soglie = CONFIG["soglie_prezzo_unitario"]
    min_buona = CONFIG["sconto_minimo_buona_occasione"]
    min_super = CONFIG["sconto_minimo_super_affare"]

    cur = conn.cursor()
    chiave_base = f"{re.sub(r'[^a-z0-9]', '', marca_low)}_{cat}"
    cur.execute("SELECT MIN(prezzo_unitario) FROM storico WHERE chiave_prodotto LIKE ?", (f"{chiave_base}%",))
    row = cur.fetchone()
    min_storico = row[0] if row and row[0] else None
    is_minimo_storico = bool(min_storico and prezzo_unit <= min_storico)
    sconto_eff = calcola_sconto_reale(item)

    if cat == "PASTA" or "pasta" in prod_low:
        is_premium = any(b in marca_low for b in CONFIG["marchi_pasta_premium"])
        if not is_premium:
            return False, 0, "Marca pasta non nella lista premium", False
        if unita_base == "kg":
            if prezzo_unit <= 1.40:
                return True, 1, f"Super prezzo pasta di marca: {prezzo_unit:.2f} €/kg", is_minimo_storico
            if prezzo_unit <= soglie["PASTA_PREMIUM_KG"]:
                return True, 2, f"Buon prezzo pasta di marca: {prezzo_unit:.2f} €/kg (soglia max {soglie['PASTA_PREMIUM_KG']} €/kg)", is_minimo_storico
            return False, 0, f"Prezzo {prezzo_unit:.2f} €/kg sopra soglia di {soglie['PASTA_PREMIUM_KG']} €/kg", False

    if cat == "DISPENSA":
        if "olio" in prod_low and ("oliva" in prod_low or "evo" in prod_low) and unita_base == "l":
            if prezzo_unit <= 7.80:
                return True, 1, f"Super prezzo Olio EVO a {prezzo_unit:.2f} €/L", is_minimo_storico
            if prezzo_unit <= soglie["OLIO_EVO_L"]:
                return True, 2, f"Buon prezzo Olio EVO a {prezzo_unit:.2f} €/L", is_minimo_storico
            return False, 0, f"Olio EVO a {prezzo_unit:.2f} €/L (soglia max {soglie['OLIO_EVO_L']} €/L)", False

        if ("caffe" in prod_low or "caffè" in prod_low):
            if unita_base == "kg" and prezzo_unit <= soglie["CAFFE_MACINATO_KG"]:
                lvl = 1 if prezzo_unit <= 10.50 else 2
                return True, lvl, f"Caffè in offerta a {prezzo_unit:.2f} €/kg", is_minimo_storico
            if unita_base == "pz" and prezzo_unit <= soglie["CAFFE_CAPSULA_PZ"]:
                lvl = 1 if prezzo_unit <= 0.19 else 2
                return True, lvl, f"Capsule/Cialde a {prezzo_unit:.2f} €/pz", is_minimo_storico

        if "tonno" in prod_low and unita_base == "kg":
            if prezzo_unit <= soglie["TONNO_KG"]:
                lvl = 1 if prezzo_unit <= 9.90 else 2
                return True, lvl, f"Tonno in offerta a {prezzo_unit:.2f} €/kg", is_minimo_storico
            return False, 0, f"Tonno a {prezzo_unit:.2f} €/kg (soglia max {soglie['TONNO_KG']} €/kg)", False

        if "passata" in prod_low and unita_base == "kg":
            if prezzo_unit <= soglie["PASSATA_POMODORO_KG"]:
                lvl = 1 if prezzo_unit <= 1.20 else 2
                return True, lvl, f"Passata a {prezzo_unit:.2f} €/kg", is_minimo_storico
            return False, 0, f"Passata a {prezzo_unit:.2f} €/kg (soglia max {soglie['PASSATA_POMODORO_KG']} €/kg)", False

        if sconto_eff >= min_super or is_minimo_storico:
            return True, 1, f"Super sconto dispensa (-{sconto_eff}% vs prezzo medio)", is_minimo_storico
        if sconto_eff >= min_buona:
            return True, 2, f"Buona offerta dispensa (-{sconto_eff}% vs prezzo medio)", is_minimo_storico
        return False, 0, f"Sconto dispensa ({sconto_eff}%) inferiore al {min_buona}%", False

    if cat == "CASA":
        if unita_base == "lavaggi":
            if prezzo_unit <= soglie["DETERSIVO_LAVATRICE_LAVAGGIO"]:
                lvl = 1 if prezzo_unit <= 0.15 else 2
                return True, lvl, f"Detersivo a {prezzo_unit:.2f} €/lavaggio", is_minimo_storico
            return False, 0, f"Detersivo a {prezzo_unit:.2f} €/lavaggio (soglia max {soglie['DETERSIVO_LAVATRICE_LAVAGGIO']} €)", False
        if "lavastoviglie" in prod_low and unita_base == "pz":
            if prezzo_unit <= soglie["DETERSIVO_LAVASTOVIGLIE_PZ"]:
                lvl = 1 if prezzo_unit <= 0.14 else 2
                return True, lvl, f"Tabs lavastoviglie a {prezzo_unit:.2f} €/pz", is_minimo_storico
            return False, 0, f"Tabs a {prezzo_unit:.2f} €/pz (soglia max {soglie['DETERSIVO_LAVASTOVIGLIE_PZ']} €)", False
        if "carta igienica" in prod_low and unita_base == "rotoli":
            if prezzo_unit <= soglie["CARTA_IGIENICA_ROTOLO"]:
                lvl = 1 if prezzo_unit <= 0.35 else 2
                return True, lvl, f"Carta igienica a {prezzo_unit:.2f} €/rotolo", is_minimo_storico
            return False, 0, f"Carta igienica a {prezzo_unit:.2f} €/rotolo (soglia max {soglie['CARTA_IGIENICA_ROTOLO']} €)", False
        if sconto_eff >= min_super or is_minimo_storico:
            return True, 1, f"Super offerta casa (-{sconto_eff}%)", is_minimo_storico
        if sconto_eff >= min_buona:
            return True, 2, f"Buona offerta casa (-{sconto_eff}%)", is_minimo_storico
        return False, 0, f"Sconto casa ({sconto_eff}%) inferiore al {min_buona}%", False

    if cat in ("VINI", "DOLCI"):
        if sconto_eff >= min_super or is_minimo_storico:
            return True, 1, f"Super occasione {cat.title()} (-{sconto_eff}%)", is_minimo_storico
        if sconto_eff >= min_buona:
            return True, 2, f"Buona occasione {cat.title()} (-{sconto_eff}%)", is_minimo_storico
        return False, 0, f"Sconto {cat.lower()} ({sconto_eff}%) inferiore al {min_buona}%", False

    return False, 0, "Categoria non monitorata", False


def is_valid_flyer_pdf(url: str) -> bool:
    low = url.lower()
    if ".pdf" not in low:
        return False
    blacklist = ["privacy", "cookie", "regolamento", "bilancio", "codice", "informativa", "condizioni", "modello"]
    return not any(b in low for b in blacklist)


def accetta_cookie(page):
    selettori = [
        "button:has-text('Accetta tutti')",
        "button:has-text('Accetta tutto')",
        "button:has-text('Accetta')",
        "button:has-text('Acconsento')",
        "#onetrust-accept-btn-handler",
        ".iubenda-cs-accept-btn"
    ]
    for sel in selettori:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible(timeout=800):
                btn.click(timeout=1500)
                page.wait_for_timeout(600)
                break
        except Exception:
            pass


def estrai_risorse_pagina(html_doc: str, base_url: str):
    soup = BeautifulSoup(html_doc, "html.parser")
    pdfs, sub_links, images = [], [], []

    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        low = href.lower()
        if is_valid_flyer_pdf(href):
            pdfs.append(href)
        elif any(k in low for k in ["volantino", "volantini", "sfoglia", "flyer"]) and href.startswith("http"):
            if href != base_url and "privacy" not in low and "cookie" not in low:
                sub_links.append(href)

    for iframe in soup.find_all("iframe", src=True):
        src = urljoin(base_url, iframe["src"].strip())
        if is_valid_flyer_pdf(src):
            pdfs.append(src)
        elif src.startswith("http"):
            sub_links.append(src)

    for img in soup.find_all("img"):
        src = img.get("data-src") or img.get("data-original") or img.get("src") or ""
        full_src = urljoin(base_url, src.strip())
        low = full_src.lower(

cd ~/caltagirone-offerte-bot && \
cat << 'EOF' > main.py
import os
import json
import re
import html
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, quote_plus
from datetime import datetime, date
from pathlib import Path
from typing import List, Optional, Tuple
import requests
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
DASHBOARD_URL = "https://andrea0020.github.io/caltagirone-offerte-bot/"
GEMINI_MODEL = "gemini-3.5-flash-lite"

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DOCS_DIR = BASE_DIR / "docs"
DB_PATH = DATA_DIR / "storico_prezzi.db"
IMG_CACHE_PATH = DATA_DIR / "immagini_cache.json"
THRESHOLDS_PATH = BASE_DIR / "thresholds.json"

with open(THRESHOLDS_PATH, "r", encoding="utf-8") as f:
    CONFIG = json.load(f)


class OffertaItem(BaseModel):
    categoria: str = Field(description="DISPENSA | PASTA | CASA | DOLCI | VINI | ALTRO")
    marca: str = Field(description="Marca del prodotto (es. Rummo, Barilla, Garofalo, Dash, Lavazza, Mulino Bianco)")
    prodotto: str = Field(description="Nome principale del prodotto (es. Pasta di Semola, Olio Extra Vergine di Oliva)")
    dettagli: Optional[str] = Field(default="", description="Specifiche su varianti, gusti, formati inclusi o caratteristiche")
    formato_valore: float = Field(description="Valore numerico del formato (es. 500 per 500g, 1 per 1L, 30 per 30 lavaggi)")
    formato_unita: str = Field(description="g | kg | ml | l | pz | lavaggi | rotoli")
    prezzo_promo: float = Field(description="Prezzo in offerta in euro")
    prezzo_pieno_visibile: Optional[float] = Field(default=None, description="Prezzo originale barrato se stampato sul volantino")
    prezzo_normale_mercato_stimato: Optional[float] = Field(default=None, description="Stima realistica del prezzo medio normale a scaffale in Italia per questo identico brand e formato")
    sconto_dichiarato_perc: Optional[int] = Field(default=None, description="Percentuale sconto se indicata sul volantino")
    nota_confezione: Optional[str] = Field(default="", description="Condizioni o note (es. bipacco, solo con app/carta fedeltà, max pezzi)")


class VolantinoEstratto(BaseModel):
    supermercato: str
    valido_dal: Optional[str] = None
    valido_fino: Optional[str] = None
    offerte: List[OffertaItem]


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS storico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chiave_prodotto TEXT,
            marca TEXT,
            prodotto TEXT,
            categoria TEXT,
            supermercato TEXT,
            prezzo_promo REAL,
            prezzo_unitario REAL,
            unita_base TEXT,
            data_rilevazione TEXT,
            valido_fino TEXT
        )
    """)
    conn.commit()
    return conn


def carica_cache_immagini() -> dict:
    if IMG_CACHE_PATH.exists():
        try:
            with open(IMG_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def salva_cache_immagini(cache: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(IMG_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def _fetch_singola_immagine(task: Tuple[str, str, str, str]) -> Tuple[str, str]:
    chiave_img, marca, prodotto, categoria = task
    query_enc = quote_plus(f"{marca} {prodotto}".strip())
    dominio = "world.openproductsfacts.org" if categoria.upper() == "CASA" else "world.openfoodfacts.org"
    url = f"https://{dominio}/cgi/search.pl?search_terms={query_enc}&search_simple=1&action=process&json=1&page_size=4"
    try:
        r = requests.get(url, headers={"User-Agent": "RadarOfferteCaltagirone/1.0"}, timeout=3.5)
        if r.status_code == 200:
            for p in r.json().get("products", []):
                candidate = p.get("image_front_url") or p.get("image_front_small_url") or p.get("image_url") or ""
                if candidate.startswith("http"):
                    return chiave_img, candidate
    except Exception:
        pass
    return chiave_img, ""


def popola_immagini_in_parallelo(schede: List[dict], cache: dict):
    da_cercare = {}
    for s in schede:
        chiave_img = re.sub(r"[^a-z0-9]", "_", f"{s['marca']}_{s['prodotto']}".lower()).strip("_")
        s["_chiave_img"] = chiave_img
        if chiave_img not in cache and chiave_img not in da_cercare and len(da_cercare) < 30:
            da_cercare[chiave_img] = (chiave_img, s["marca"], s["prodotto"], s["categoria"])

    if da_cercare:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for k, url in pool.map(_fetch_singola_immagine, da_cercare.values()):
                cache[k] = url

    for s in schede:
        k = s.pop("_chiave_img", "")
        s["immagine_url"] = cache.get(k, "")


def calcola_prezzo_unitario(valore: float, unita: str, prezzo: float):
    u = unita.lower().strip()
    if valore <= 0:
        return prezzo, u
    if u == "g":
        return round(prezzo / (valore / 1000.0), 2), "kg"
    if u == "kg":
        return round(prezzo / valore, 2), "kg"
    if u == "ml":
        return round(prezzo / (valore / 1000.0), 2), "l"
    if u == "l":
        return round(prezzo / valore, 2), "l"
    return round(prezzo / valore, 2), u


def genera_chiave_normalizzata(marca: str, prodotto: str, valore: float, unita: str, prezzo: float) -> str:
    m = re.sub(r"[^a-z0-9]", "", marca.lower())
    parole = [w for w in re.sub(r"[^a-z0-9\s]", "", prodotto.lower()).split() if len(w) > 2][:3]
    p_slug = "_".join(sorted(parole))
    val_norm = int(round(valore))
    prezzo_cent = int(round(prezzo * 100))
    return f"{m}_{p_slug}_{val_norm}{unita.lower()}_{prezzo_cent}"


def calcola_sconto_reale(item: OffertaItem) -> int:
    sconti = []
    if item.sconto_dichiarato_perc and 0 < item.sconto_dichiarato_perc < 90:
        sconti.append(item.sconto_dichiarato_perc)
    if item.prezzo_pieno_visibile and item.prezzo_pieno_visibile > item.prezzo_promo:
        sconti.append(round((1 - item.prezzo_promo / item.prezzo_pieno_visibile) * 100))
    if item.prezzo_normale_mercato_stimato and item.prezzo_normale_mercato_stimato > item.prezzo_promo:
        sconti.append(round((1 - item.prezzo_promo / item.prezzo_normale_mercato_stimato) * 100))
    return max(sconti) if sconti else 0


def valuta_convenienza(item: OffertaItem, prezzo_unit: float, unita_base: str, conn: sqlite3.Connection):
    marca_low = item.marca.lower().strip()
    prod_low = item.prodotto.lower().strip()
    cat = item.categoria.upper().strip()
    soglie = CONFIG["soglie_prezzo_unitario"]
    min_buona = CONFIG["sconto_minimo_buona_occasione"]
    min_super = CONFIG["sconto_minimo_super_affare"]

    cur = conn.cursor()
    chiave_base = f"{re.sub(r'[^a-z0-9]', '', marca_low)}_{cat}"
    cur.execute("SELECT MIN(prezzo_unitario) FROM storico WHERE chiave_prodotto LIKE ?", (f"{chiave_base}%",))
    row = cur.fetchone()
    min_storico = row[0] if row and row[0] else None
    is_minimo_storico = bool(min_storico and prezzo_unit <= min_storico)
    sconto_eff = calcola_sconto_reale(item)

    if cat == "PASTA" or "pasta" in prod_low:
        is_premium = any(b in marca_low for b in CONFIG["marchi_pasta_premium"])
        if not is_premium:
            return False, 0, "Marca pasta non nella lista premium", False
        if unita_base == "kg":
            if prezzo_unit <= 1.40:
                return True, 1, f"Super prezzo pasta di marca: {prezzo_unit:.2f} €/kg", is_minimo_storico
            if prezzo_unit <= soglie["PASTA_PREMIUM_KG"]:
                return True, 2, f"Buon prezzo pasta di marca: {prezzo_unit:.2f} €/kg (soglia max {soglie['PASTA_PREMIUM_KG']} €/kg)", is_minimo_storico
            return False, 0, f"Prezzo {prezzo_unit:.2f} €/kg sopra soglia di {soglie['PASTA_PREMIUM_KG']} €/kg", False

    if cat == "DISPENSA":
        if "olio" in prod_low and ("oliva" in prod_low or "evo" in prod_low) and unita_base == "l":
            if prezzo_unit <= 7.80:
                return True, 1, f"Super prezzo Olio EVO a {prezzo_unit:.2f} €/L", is_minimo_storico
            if prezzo_unit <= soglie["OLIO_EVO_L"]:
                return True, 2, f"Buon prezzo Olio EVO a {prezzo_unit:.2f} €/L", is_minimo_storico
            return False, 0, f"Olio EVO a {prezzo_unit:.2f} €/L (soglia max {soglie['OLIO_EVO_L']} €/L)", False

        if ("caffe" in prod_low or "caffè" in prod_low):
            if unita_base == "kg" and prezzo_unit <= soglie["CAFFE_MACINATO_KG"]:
                lvl = 1 if prezzo_unit <= 10.50 else 2
                return True, lvl, f"Caffè in offerta a {prezzo_unit:.2f} €/kg", is_minimo_storico
            if unita_base == "pz" and prezzo_unit <= soglie["CAFFE_CAPSULA_PZ"]:
                lvl = 1 if prezzo_unit <= 0.19 else 2
                return True, lvl, f"Capsule/Cialde a {prezzo_unit:.2f} €/pz", is_minimo_storico

        if "tonno" in prod_low and unita_base == "kg":
            if prezzo_unit <= soglie["TONNO_KG"]:
                lvl = 1 if prezzo_unit <= 9.90 else 2
                return True, lvl, f"Tonno in offerta a {prezzo_unit:.2f} €/kg", is_minimo_storico
            return False, 0, f"Tonno a {prezzo_unit:.2f} €/kg (soglia max {soglie['TONNO_KG']} €/kg)", False

        if "passata" in prod_low and unita_base == "kg":
            if prezzo_unit <= soglie["PASSATA_POMODORO_KG"]:
                lvl = 1 if prezzo_unit <= 1.20 else 2
                return True, lvl, f"Passata a {prezzo_unit:.2f} €/kg", is_minimo_storico
            return False, 0, f"Passata a {prezzo_unit:.2f} €/kg (soglia max {soglie['PASSATA_POMODORO_KG']} €/kg)", False

        if sconto_eff >= min_super or is_minimo_storico:
            return True, 1, f"Super sconto dispensa (-{sconto_eff}% vs prezzo medio)", is_minimo_storico
        if sconto_eff >= min_buona:
            return True, 2, f"Buona offerta dispensa (-{sconto_eff}% vs prezzo medio)", is_minimo_storico
        return False, 0, f"Sconto dispensa ({sconto_eff}%) inferiore al {min_buona}%", False

    if cat == "CASA":
        if unita_base == "lavaggi":
            if prezzo_unit <= soglie["DETERSIVO_LAVATRICE_LAVAGGIO"]:
                lvl = 1 if prezzo_unit <= 0.15 else 2
                return True, lvl, f"Detersivo a {prezzo_unit:.2f} €/lavaggio", is_minimo_storico
            return False, 0, f"Detersivo a {prezzo_unit:.2f} €/lavaggio (soglia max {soglie['DETERSIVO_LAVATRICE_LAVAGGIO']} €)", False
        if "lavastoviglie" in prod_low and unita_base == "pz":
            if prezzo_unit <= soglie["DETERSIVO_LAVASTOVIGLIE_PZ"]:
                lvl = 1 if prezzo_unit <= 0.14 else 2
                return True, lvl, f"Tabs lavastoviglie a {prezzo_unit:.2f} €/pz", is_minimo_storico
            return False, 0, f"Tabs a {prezzo_unit:.2f} €/pz (soglia max {soglie['DETERSIVO_LAVASTOVIGLIE_PZ']} €)", False
        if "carta igienica" in prod_low and unita_base == "rotoli":
            if prezzo_unit <= soglie["CARTA_IGIENICA_ROTOLO"]:
                lvl = 1 if prezzo_unit <= 0.35 else 2
                return True, lvl, f"Carta igienica a {prezzo_unit:.2f} €/rotolo", is_minimo_storico
            return False, 0, f"Carta igienica a {prezzo_unit:.2f} €/rotolo (soglia max {soglie['CARTA_IGIENICA_ROTOLO']} €)", False
        if sconto_eff >= min_super or is_minimo_storico:
            return True, 1, f"Super offerta casa (-{sconto_eff}%)", is_minimo_storico
        if sconto_eff >= min_buona:
            return True, 2, f"Buona offerta casa (-{sconto_eff}%)", is_minimo_storico
        return False, 0, f"Sconto casa ({sconto_eff}%) inferiore al {min_buona}%", False

    if cat in ("VINI", "DOLCI"):
        if sconto_eff >= min_super or is_minimo_storico:
            return True, 1, f"Super occasione {cat.title()} (-{sconto_eff}%)", is_minimo_storico
        if sconto_eff >= min_buona:
            return True, 2, f"Buona occasione {cat.title()} (-{sconto_eff}%)", is_minimo_storico
        return False, 0, f"Sconto {cat.lower()} ({sconto_eff}%) inferiore al {min_buona}%", False

    return False, 0, "Categoria non monitorata", False


def is_valid_flyer_pdf(url: str) -> bool:
    low = url.lower()
    if ".pdf" not in low:
        return False
    blacklist = ["privacy", "cookie", "regolamento", "bilancio", "codice", "informativa", "condizioni", "modello"]
    return not any(b in low for b in blacklist)


def accetta_cookie(page):
    selettori = [
        "button:has-text('Accetta tutti')",
        "button:has-text('Accetta tutto')",
        "button:has-text('Accetta')",
        "button:has-text('Acconsento')",
        "#onetrust-accept-btn-handler",
        ".iubenda-cs-accept-btn"
    ]
    for sel in selettori:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible(timeout=800):
                btn.click(timeout=1500)
                page.wait_for_timeout(600)
                break
        except Exception:
            pass


def estrai_risorse_pagina(html_doc: str, base_url: str):
    soup = BeautifulSoup(html_doc, "html.parser")
    pdfs, sub_links, images = [], [], []

    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        low = href.lower()
        if is_valid_flyer_pdf(href):
            pdfs.append(href)
        elif any(k in low for k in ["volantino", "volantini", "sfoglia", "flyer"]) and href.startswith("http"):
            if href != base_url and "privacy" not in low and "cookie" not in low:
                sub_links.append(href)

    for iframe in soup.find_all("iframe", src=True):
        src = urljoin(base_url, iframe["src"].strip())
        if is_valid_flyer_pdf(src):
            pdfs.append(src)
        elif src.startswith("http"):
            sub_links.append(src)

    for img in soup.find_all("img"):
        src = img.get("data-src") or img.get("data-original") or img.get("src") or ""
        full_src = urljoin(base_url, src.strip())
        low = full_src.lower()
        if full_src.startswith("http") and not low.endswith(".svg") and "logo" not in low and "icon" not in low:
            if any(k in low for k in ["volantino", "flyer", "page", "offerte", "promo", "upload", "wp-content", "sfoglia", "pag"]):
                images.append(full_src)

    testo = soup.get_text(" ", strip=True)[:10000]
    return list(dict.fromkeys(pdfs)), list(dict.fromkeys(sub_links)), list(dict.fromkeys(images)), testo


def esplora_volantino_md(page) -> dict:
    md_url = "https://www.mdspa.it/sfogliatore/?id_pv=895"
    all_pdfs, all_imgs, all_texts, screenshots = [], [], [], []

    def on_md_response(resp):
        try:
            u = resp.url
            ct = resp.headers.get("content-type", "").lower()
            if is_valid_flyer_pdf(u) or ("application/pdf" in ct and is_valid_flyer_pdf(u + ".pdf")):
                all_pdfs.append(u)
        except Exception:
            pass

    page.on("response", on_md_response)
    try:
        resp = page.goto(md_url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(3000)
        accetta_cookie(page)
        status = resp.status if resp else 0
        print(f"[INFO] MD ({md_url}) -> HTTP {status}")

        if status == 200:
            p0, _, i0, t0 = estrai_risorse_pagina(page.content(), page.url)
            all_pdfs.extend(p0)
            all_imgs.extend(i0)
            all_texts.append(t0)

            for sel in ["a[href*='.pdf']", "a:has-text('PDF')", "button:has-text('PDF')", "a:has-text('Scarica')"]:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0:
                        href = loc.get_attribute("href")
                        if href and is_valid_flyer_pdf(urljoin(page.url, href)):
                            all_pdfs.append(urljoin(page.url, href))
                except Exception:
                    pass

            screenshots.append(page.screenshot(type="jpeg", quality=75, full_page=False))

            for step in range(1, 13):
                try:
                    page.keyboard.press("ArrowRight")
                    page.wait_for_timeout(750)
                    if step in (2, 4, 6, 8, 10, 12):
                        screenshots.append(page.screenshot(type="jpeg", quality=75, full_page=False))
                except Exception:
                    break
    except Exception as e:
        print(f"[WARN] Errore browser MD ({md_url}): {e}")
    finally:
        page.remove_listener("response", on_md_response)

    return {
        "supermercato": "MD",
        "pdf_urls": list(dict.fromkeys(all_pdfs))[:2],
        "page_images": list(dict.fromkeys(all_imgs))[:6],
        "screenshots": screenshots[:6],
        "html_snippet": "\n".join(all_texts)[:12000]
    }


def recupera_link_volantini_caltagirone() -> List[dict]:
    fonti = [
        ("ARD", [
            "https://www.arddiscount.it/volantino/",
            "https://www.arddiscount.it/punti-vendita/caltagirone/via-pietro-novelli-14/"
        ]),
        ("DECO", [
            "https://supermercatideco.gruppoarena.it/volantini/",
            "https://supermercatideco.gruppoarena.it/punti-vendita/superstore-deco-ct-947/"
        ]),
        ("SUPERCONVENIENTE", [
            "https://superconveniente.gruppoarena.it/volantini/",
            "https://superconveniente.gruppoarena.it/punti-vendita/superconveniente-ct-939/"
        ])
    ]

    risultati = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36",
            locale="it-IT",
            viewport={"width": 1366, "height": 950}
        )
        page = context.new_page()

        md_data = esplora_volantino_md(page)
        print(f"[INFO] MD: trovati {len(md_data['pdf_urls'])} PDF, {len(md_data['page_images'])} immagini, {len(md_data['screenshots'])} screenshot.")
        risultati.append(md_data)

        for insegna, urls in fonti:
            all_pdfs, all_imgs, all_texts, screenshots = [], [], [], []
            visited = set()

            def on_response(resp):
                try:
                    u = resp.url
                    ct = resp.headers.get("content-type", "").lower()
                    if is_valid_flyer_pdf(u) or ("application/pdf" in ct and is_valid_flyer_pdf(u + ".pdf")):
                        all_pdfs.append(u)
                except Exception:
                    pass

            page.on("response", on_response)

            for url in urls:
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=22000)
                    page.wait_for_timeout(2500)
                    accetta_cookie(page)
                    status = resp.status if resp else 0
                    print(f"[INFO] {insegna} ({url}) -> HTTP {status}")
                    visited.add(url)

                    if status == 200:
                        if insegna == "ARD":
                            for label in ["Sicilia", "SICILIA", "Caltagirone"]:
                                loc = page.locator(f"text={label}").first
                                if loc.count() > 0:
                                    try:
                                        loc.click(timeout=1800)
                                        page.wait_for_timeout(1800)
                                    except Exception:
                                        pass
                            screenshots.append(page.screenshot(type="jpeg", quality=75, full_page=True))

                        html_doc = page.content()
                        pdfs, sub_links, imgs, txt = estrai_risorse_pagina(html_doc, url)
                        all_pdfs.extend(pdfs)
                        all_imgs.extend(imgs)
                        all_texts.append(txt)

                        for sub in sub_links[:2]:
                            if sub not in visited:
                                visited.add(sub)
                                try:
                                    r2 = page.goto(sub, wait_until="domcontentloaded", timeout=18000)
                                    page.wait_for_timeout(2000)
                                    if r2 and r2.status == 200:
                                        p2, _, i2, t2 = estrai_risorse_pagina(page.content(), sub)
                                        all_pdfs.extend(p2)
                                        all_imgs.extend(i2)
                                        all_texts.append(t2)
                                except Exception:
                                    pass
                except Exception as e:
                    print(f"[WARN] Errore browser {insegna} ({url}): {e}")

            page.remove_listener("response", on_response)
            pdfs_unici = list(dict.fromkeys(all_pdfs))[:2]
            imgs_uniche = list(dict.fromkeys(all_imgs))[:6]
            print(f"[INFO] {insegna}: trovati {len(pdfs_unici)} PDF, {len(imgs_uniche)} immagini, {len(screenshots)} screenshot.")

            risultati.append({
                "supermercato": insegna,
                "pdf_urls": pdfs_unici,
                "page_images": imgs_uniche,
                "screenshots": screenshots[:3],
                "html_snippet": "\n".join(all_texts)[:12000]
            })

        browser.close()

    return risultati


def analizza_con_gemini(supermercato: str, pdf_urls: List[str], immagini_urls: List[str], screenshots: List[bytes], testo_pagina: str) -> Optional[VolantinoEstratto]:
    if not GEMINI_API_KEY:
        print("[ERR] GEMINI_API_KEY mancante.")
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36"}

    prompt = f"""
    Sei un analista esperto di GDO italiana in Sicilia (Caltagirone, CAP 95041).
    Analizza il volantino/materiale promozionale del supermercato {supermercato}.
    Estrai TUTTI i prodotti in offerta appartenenti alle seguenti categorie:
    - PASTA (solo marchi famosi: Barilla, De Cecco, Garofalo, Rummo, Voiello, La Molisana, Divella, Armando, Granoro)
    - DISPENSA (olio EVO, caffè, tonno, passata di pomodoro, sughi pronti, legumi, conserve, farina, zucchero, latte UHT, riso, condimenti)
    - CASA (detersivi lavatrice, lavastoviglie, ammorbidente, carta igienica, asciugatutto, sgrassatori, candeggina)
    - DOLCI (biscotti, frollini, merendine, cioccolato, creme spalmabili, colombe/panettoni, gelato confezionato)
    - VINI (vini DOC/DOCG/IGT siciliani e nazionali, spumanti, prosecco, amari/liquori)

    Ignora prodotti freschi deperibili (ortofrutta sfusa, macelleria banco taglio, pescheria).
    Per OGNI prodotto:
    1. Indica 'dettagli' (varianti, formati, gusti o caratteristiche) e 'nota_confezione' (es. bipacco, solo con app/carta fedeltà).
    2. Se sul volantino è stampato un prezzo barrato, inseriscilo in 'prezzo_pieno_visibile'.
    3. Compila SEMPRE 'prezzo_normale_mercato_stimato' con una stima realistica del prezzo medio normale a scaffale in Italia per quello stesso brand e formato.
    4. Calcola con precisione formato_valore e formato_unita (es. 500 g -> formato_valore: 500, formato_unita: "g").
    """

    contenuti = [prompt]
    uploaded_files = []
    allegati_visivi = 0

    for pdf_url in pdf_urls[:2]:
        try:
            r = requests.get(pdf_url, headers=headers, timeout=20)
            if r.status_code == 200 and len(r.content) > 100_000:
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                    tmp.write(r.content)
                    tmp_path = tmp.name
                f_up = client.files.upload(file=tmp_path)
                os.remove(tmp_path)
                uploaded_files.append(f_up)
                contenuti.append(f_up)
                allegati_visivi += 1
                print(f"[INFO] {supermercato}: caricato PDF su Gemini ({round(len(r.content)/1024)} KB)")
        except Exception as e:
            print(f"[WARN] Download/Upload PDF fallito ({pdf_url}): {e}")

    if allegati_visivi == 0:
        for sc in screenshots[:6]:
            contenuti.append(types.Part.from_bytes(data=sc, mime_type="image/jpeg"))
            allegati_visivi += 1

    if allegati_visivi == 0:
        for img_url in immagini_urls[:6]:
            try:
                r = requests.get(img_url, headers=headers, timeout=8)
                ct = r.headers.get("Content-Type", "")
                if r.status_code == 200 and "image" in ct and len(r.content) > 20000:
                    mime = ct.split(";")[0].strip()
                    contenuti.append(types.Part.from_bytes(data=r.content, mime_type=mime))
                    allegati_visivi += 1
            except Exception:
                pass

    if testo_pagina:
        contenuti.append(f"Testo pagina web:\n{testo_pagina}")

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=contenuti,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=VolantinoEstratto,
                temperature=0.1,
            ),
        )
        data = json.loads(response.text)
        estratto = VolantinoEstratto(**data)
        print(f"[INFO] {supermercato}: estratti {len(estratto.offerte)} prodotti grezzi da Gemini.")
        return estratto
    except Exception as e:
        print(f"[ERR] Gemini parsing fallito per {supermercato}: {e}")
        return None
    finally:
        for f_up in uploaded_files:
            try:
                client.files.delete(name=f_up.name)
            except Exception:
                pass


def invia_notifica_telegram(schede_aggregate: List[dict], stato_supermercati: List[dict]):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[INFO] Credenziali Telegram non configurate. Salto invio.")
        return

    oggi_str = datetime.now().strftime("%d/%m/%Y")
    header = (
        f"🛒 <b>BOLLETTINO OCCASIONI CALTAGIRONE ({oggi_str})</b>\n"
        f"<i>Confronto automatico ARD • MD • Decò • SuperConveniente</i>\n\n"
    )
    messaggi = []
    blocco_corrente = header

    if not schede_aggregate:
        blocco_corrente += "ℹ️ Nessun prodotto oggi scende sotto le soglie di convenienza impostate.\n\n"
    else:
        for idx_item, s in enumerate(schede_aggregate, start=1):
            if s["minimo_storico"]:
                badge_top = "🔥 <b>MINIMO STORICO!</b>\n"
            elif s["priorita"] == 1:
                badge_top = "⭐ <b>SUPER AFFARE</b>\n"
            else:
                badge_top = "✅ <b>BUONA OCCASIONE</b>\n"

            supermercati_str = " + ".join([f"<b>{html.escape(sup)}</b>" for sup in s["supermercati"]])
            marca_esc = html.escape(s["marca"].upper())
            prod_esc = html.escape(s["prodotto"])
            form_esc = html.escape(s["formato"])
            motivo_esc = html.escape(s["motivo"])
            val_esc = html.escape(str(s["valido_fino"] or "fino ad esaurimento scorte"))

            dettagli_parts = []
            if s.get("dettagli"):
                dettagli_parts.append(html.escape(s["dettagli"]))
            if s.get("nota_confezione"):
                dettagli_parts.append(html.escape(s["nota_confezione"]))
            riga_dettagli = f"📝 <i>{' • '.join(dettagli_parts)}</i>\n" if dettagli_parts else ""

            prezzo_pieno_str = ""
            rif_prezzo = s.get("prezzo_pieno")
            if rif_prezzo and rif_prezzo > s["prezzo_promo"]:
                sconto_pct = round((1 - s["prezzo_promo"] / rif_prezzo) * 100)
                etichetta_rif = "anziché" if s.get("prezzo_pieno_certo") else "media scaffale"
                prezzo_pieno_str = f" ({etichetta_rif} <s>{rif_prezzo:.2f} €</s>, <b>-{sconto_pct}%</b>)"

            riga = (
                f"{badge_top}"
                f"<b>{idx_item}. {marca_esc} — {prod_esc}</b> ({form_esc})\n"
                f"{riga_dettagli}"
                f"💶 Prezzo: <b>{s['prezzo_promo']:.2f} €</b>{prezzo_pieno_str}\n"
                f"⚖️ Prezzo unitario: <b>{s['prezzo_unitario']:.2f} €/{s['unita_base']}</b>\n"
                f"🏪 Supermercato: {supermercati_str}\n"
                f"💡 Valutazione: {motivo_esc}\n"
                f"📅 Validità: {val_esc}\n"
                f"────────────────────\n"
            )
            if len(blocco_corrente) + len(riga) > 3400:
                messaggi.append(blocco_corrente)
                blocco_corrente = riga
            else:
                blocco_corrente += riga

    riepilogo_scan = "\n📊 <b>STATO LETTURA VOLANTINI OGGI:</b>\n"
    for st in stato_supermercati:
        icona = "🟢" if st["prodotti_letti"] > 0 else "🟡"
        riepilogo_scan += f"{icona} <b>{html.escape(st['supermercato'])}</b>: {st['prodotti_letti']} articoli letti → <b>{st['offerte_valide']} occasioni</b>\n"

    if len(blocco_corrente) + len(riepilogo_scan) > 3800:
        messaggi.append(blocco_corrente)
        messaggi.append(riepilogo_scan)
    else:
        blocco_corrente += riepilogo_scan
        messaggi.append(blocco_corrente)

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for idx, msg in enumerate(messaggi, start=1):
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        if idx == len(messaggi):
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "🌐 Apri Dashboard Web & Lista Spesa", "url": DASHBOARD_URL}]
                ]
            }
        try:
            r = requests.post(url, json=payload, timeout=20)
            print(f"[INFO] Invio Telegram blocco {idx}/{len(messaggi)} -> HTTP {r.status_code}")
        except Exception as e:
            print(f"[WARN] Errore invio Telegram blocco {idx}/{len(messaggi)}: {e}")


def main():
    conn = init_db()
    img_cache = carica_cache_immagini()
    volantini = recupera_link_volantini_caltagirone()
    schede_map = {}
    scartati_list = []
    stato_supermercati = []
    oggi_iso = date.today().isoformat()

    for v in volantini:
        insegna = v["supermercato"]
        estratto = analizza_con_gemini(insegna, v["pdf_urls"], v["page_images"], v["screenshots"], v["html_snippet"])
        num_grezzi = len(estratto.offerte) if estratto else 0
        num_accettati = 0

        if estratto:
            for item in estratto.offerte:
                p_unit, u_base = calcola_prezzo_unitario(item.formato_valore, item.formato_unita, item.prezzo_promo)
                chiave = genera_chiave_normalizzata(item.marca, item.prodotto, item.formato_valore, item.formato_unita, item.prezzo_promo)
                formato_str = f"{int(item.formato_valore) if item.formato_valore.is_integer() else item.formato_valore} {item.formato_unita}"

                conn.execute("""
                    INSERT INTO storico (chiave_prodotto, marca, prodotto, categoria, supermercato, prezzo_promo, prezzo_unitario, unita_base, data_rilevazione, valido_fino)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (chiave, item.marca, item.prodotto, item.categoria, insegna, item.prezzo_promo, p_unit, u_base, oggi_iso, estratto.valido_fino))

                valido, priorita, motivo, is_min = valuta_convenienza(item, p_unit, u_base, conn)
                if not valido:
                    scartati_list.append({
                        "supermercato": insegna,
                        "categoria": item.categoria.upper(),
                        "marca": item.marca,
                        "prodotto": item.prodotto,
                        "dettagli": item.dettagli or "",
                        "formato": formato_str,
                        "prezzo_promo": item.prezzo_promo,
                        "prezzo_unitario": p_unit,
                        "unita_base": u_base,
                        "motivo_scarto": motivo
                    })
                    continue

                num_accettati += 1
                prezzo_rif = item.prezzo_pieno_visibile or item.prezzo_normale_mercato_stimato
                prezzo_certo = bool(item.prezzo_pieno_visibile and item.prezzo_pieno_visibile > item.prezzo_promo)

                if chiave not in schede_map:
                    schede_map[chiave] = {
                        "id": chiave,
                        "categoria": item.categoria.upper(),
                        "marca": item.marca,
                        "prodotto": item.prodotto,
                        "dettagli": item.dettagli or "",
                        "nota_confezione": item.nota_confezione or "",
                        "formato": formato_str,
                        "immagine_url": "",
                        "prezzo_promo": item.prezzo_promo,
                        "prezzo_pieno": prezzo_rif,
                        "prezzo_pieno_certo": prezzo_certo,
                        "prezzo_unitario": p_unit,
                        "unita_base": u_base,
                        "supermercati": [insegna],
                        "priorita": priorita,
                        "motivo": motivo,
                        "minimo_storico": is_min,
                        "valido_fino": estratto.valido_fino or "Esaurimento scorte"
                    }
                else:
                    if insegna not in schede_map[chiave]["supermercati"]:
                        schede_map[chiave]["supermercati"].append(insegna)
                    schede_map[chiave]["minimo_storico"] = schede_map[chiave]["minimo_storico"] or is_min
                    schede_map[chiave]["priorita"] = min(schede_map[chiave]["priorita"], priorita)

        stato_supermercati.append({
            "supermercato": insegna,
            "pdf_trovati": len(v["pdf_urls"]),
            "immagini_trovate": len(v["page_images"]) + len(v["screenshots"]),
            "prodotti_letti": num_grezzi,
            "offerte_valide": num_accettati
        })

    schede_ordinate = sorted(
        schede_map.values(),
        key=lambda x: (x["priorita"], not x["minimo_storico"], x["prezzo_unitario"])
    )

    popola_immagini_in_parallelo(schede_ordinate, img_cache)
    salva_cache_immagini(img_cache)
    conn.commit()
    conn.close()

    output_dashboard = {
        "ultimo_aggiornamento": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "citta": "Caltagirone (95041)",
        "totale_offerte": len(schede_ordinate),
        "stato_supermercati": stato_supermercati,
        "offerte": schede_ordinate,
        "scartati": scartati_list[:100]
    }
    with open(DOCS_DIR / "offerte.json", "w", encoding="utf-8") as f:
        json.dump(output_dashboard, f, ensure_ascii=False, indent=2)

    invia_notifica_telegram(schede_ordinate, stato_supermercati)
    print(f"[OK] Elaborazione completata. Trovate {len(schede_ordinate)} vere occasioni (scartati {len(scartati_list)} prodotti).")


if __name__ == "__main__":
    main()
