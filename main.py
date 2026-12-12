import os
import json
import re
import sqlite3
from urllib.parse import urljoin
from datetime import datetime, date
from pathlib import Path
from typing import List, Optional
import requests
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
GEMINI_MODEL = "gemini-3.5-flash-lite"

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DOCS_DIR = BASE_DIR / "docs"
DB_PATH = DATA_DIR / "storico_prezzi.db"
THRESHOLDS_PATH = BASE_DIR / "thresholds.json"

with open(THRESHOLDS_PATH, "r", encoding="utf-8") as f:
    CONFIG = json.load(f)


class OffertaItem(BaseModel):
    categoria: str = Field(description="DISPENSA | PASTA | CASA | DOLCI | VINI | ALTRO")
    marca: str = Field(description="Marca del prodotto (es. Rummo, Barilla, Dash, Lavazza)")
    prodotto: str = Field(description="Nome e descrizione del prodotto (es. Spaghetti n.5)")
    formato_valore: float = Field(description="Valore numerico del formato (es. 500 per 500g, 1 per 1L, 30 per 30 lavaggi)")
    formato_unita: str = Field(description="g | kg | ml | l | pz | lavaggi | rotoli")
    prezzo_promo: float = Field(description="Prezzo in offerta in euro")
    prezzo_pieno_stimato: Optional[float] = Field(default=None, description="Prezzo originale barrato se visibile sul volantino")
    sconto_dichiarato_perc: Optional[int] = Field(default=None, description="Percentuale sconto se indicata")
    nota_confezione: Optional[str] = Field(default="", description="Eventuali note es. bipacco, max 3 pezzi")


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


def valuta_convenienza(item: OffertaItem, prezzo_unit: float, unita_base: str, conn: sqlite3.Connection):
    marca_low = item.marca.lower().strip()
    prod_low = item.prodotto.lower().strip()
    cat = item.categoria.upper().strip()
    soglie = CONFIG["soglie_prezzo_unitario"]

    cur = conn.cursor()
    chiave_base = f"{re.sub(r'[^a-z0-9]', '', marca_low)}_{cat}"
    cur.execute("SELECT MIN(prezzo_unitario) FROM storico WHERE chiave_prodotto LIKE ?", (f"{chiave_base}%",))
    row = cur.fetchone()
    min_storico = row[0] if row and row[0] else None
    is_minimo_storico = bool(min_storico and prezzo_unit <= min_storico)

    if cat == "PASTA" or "pasta" in prod_low:
        is_premium = any(b in marca_low for b in CONFIG["marchi_pasta_premium"])
        if not is_premium:
            return False, 0, "Marca pasta non nella lista premium", False
        if unita_base == "kg" and prezzo_unit <= soglie["PASTA_PREMIUM_KG"]:
            return True, 1, f"Pasta di marca a {prezzo_unit:.2f} €/kg (soglia <= {soglie['PASTA_PREMIUM_KG']} €/kg)", is_minimo_storico
        return False, 0, "Prezzo pasta non sufficientemente basso", False

    if cat == "DISPENSA":
        if "olio" in prod_low and ("oliva" in prod_low or "evo" in prod_low) and unita_base == "l":
            if prezzo_unit <= soglie["OLIO_EVO_L"]:
                return True, 1, f"Olio EVO a {prezzo_unit:.2f} €/L", is_minimo_storico
        if ("caffe" in prod_low or "caffè" in prod_low):
            if unita_base == "kg" and prezzo_unit <= soglie["CAFFE_MACINATO_KG"]:
                return True, 1, f"Caffè a {prezzo_unit:.2f} €/kg", is_minimo_storico
            if unita_base == "pz" and prezzo_unit <= soglie["CAFFE_CAPSULA_PZ"]:
                return True, 1, f"Capsule/Cialde a {prezzo_unit:.2f} €/pz", is_minimo_storico
        if "tonno" in prod_low and unita_base == "kg" and prezzo_unit <= soglie["TONNO_KG"]:
            return True, 1, f"Tonno a {prezzo_unit:.2f} €/kg", is_minimo_storico
        if "passata" in prod_low and unita_base == "kg" and prezzo_unit <= soglie["PASSATA_POMODORO_KG"]:
            return True, 1, f"Passata a {prezzo_unit:.2f} €/kg", is_minimo_storico

        if (item.sconto_dichiarato_perc and item.sconto_dichiarato_perc >= 30) or is_minimo_storico:
            return True, 1, f"Sconto dispensa -{item.sconto_dichiarato_perc or 30}%", is_minimo_storico

    if cat == "CASA":
        if unita_base == "lavaggi" and prezzo_unit <= soglie["DETERSIVO_LAVATRICE_LAVAGGIO"]:
            return True, 1, f"Detersivo a {prezzo_unit:.2f} €/lavaggio", is_minimo_storico
        if "lavastoviglie" in prod_low and unita_base == "pz" and prezzo_unit <= soglie["DETERSIVO_LAVASTOVIGLIE_PZ"]:
            return True, 1, f"Tabs lavastoviglie a {prezzo_unit:.2f} €/pz", is_minimo_storico
        if "carta igienica" in prod_low and unita_base == "rotoli" and prezzo_unit <= soglie["CARTA_IGIENICA_ROTOLO"]:
            return True, 1, f"Carta igienica a {prezzo_unit:.2f} €/rotolo", is_minimo_storico
        if item.sconto_dichiarato_perc and item.sconto_dichiarato_perc >= 35:
            return True, 1, f"Super offerta casa -{item.sconto_dichiarato_perc}%", is_minimo_storico

    if cat in ("VINI", "DOLCI"):
        sconto_calc = 0
        if item.prezzo_pieno_stimato and item.prezzo_pieno_stimato > item.prezzo_promo:
            sconto_calc = round((1 - item.prezzo_promo / item.prezzo_pieno_stimato) * 100)
        sconto_eff = max(sconto_calc, item.sconto_dichiarato_perc or 0)
        if sconto_eff >= CONFIG["sconto_minimo_percentuale_altre_categorie"] or is_minimo_storico:
            return True, 2, f"Occasione {cat.title()} (-{sconto_eff}%)", is_minimo_storico

    return False, 0, "Sotto soglia convenienza", False


def estrai_risorse_pagina(html: str, base_url: str):
    soup = BeautifulSoup(html, "html.parser")
    pdfs = []
    sub_links = []
    images = []

    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        low = href.lower()
        if ".pdf" in low:
            pdfs.append(href)
        elif any(k in low for k in ["volantino", "volantini", "sfoglia", "offerte", "flyer"]) and href.startswith("http"):
            if href != base_url:
                sub_links.append(href)

    for iframe in soup.find_all("iframe", src=True):
        src = urljoin(base_url, iframe["src"].strip())
        if ".pdf" in src.lower():
            pdfs.append(src)
        elif src.startswith("http"):
            sub_links.append(src)

    for img in soup.find_all("img"):
        src = img.get("data-src") or img.get("src") or ""
        full_src = urljoin(base_url, src.strip())
        low = full_src.lower()
        if full_src.startswith("http") and not low.endswith(".svg") and "logo" not in low and "icon" not in low:
            if any(k in low for k in ["volantino", "flyer", "page", "offerte", "promo", "upload", "wp-content"]):
                images.append(full_src)

    testo = soup.get_text(" ", strip=True)[:10000]
    return list(dict.fromkeys(pdfs)), list(dict.fromkeys(sub_links)), list(dict.fromkeys(images)), testo


def recupera_link_volantini_caltagirone() -> List[dict]:
    fonti = [
        ("ARD", [
            "https://www.arddiscount.it/punti-vendita/caltagirone/via-pietro-novelli-14/",
            "https://www.arddiscount.it/punti-vendita/catania/"
        ]),
        ("MD", [
            "https://www.mdspa.it/punti-vendita/Sicilia/CT-Catania/895-Caltagirone/",
            "https://www.mdspa.it/volantino/"
        ]),
        ("DECO", [
            "https://supermercatideco.gruppoarena.it/punti-vendita/superstore-deco-ct-947/",
            "https://supermercatideco.gruppoarena.it/volantini/"
        ]),
        ("SUPERCONVENIENTE", [
            "https://superconveniente.gruppoarena.it/punti-vendita/superconveniente-ct-939/",
            "https://superconveniente.gruppoarena.it/volantini/"
        ])
    ]

    risultati = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36",
            locale="it-IT"
        )
        page = context.new_page()

        for insegna, urls in fonti:
            all_pdfs, all_imgs, all_texts = [], [], []
            visited = set()

            for url in urls:
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(2500)
                    status = resp.status if resp else 0
                    print(f"[INFO] {insegna} ({url}) -> HTTP {status}")
                    visited.add(url)
                    if status == 200:
                        html = page.content()
                        pdfs, sub_links, imgs, txt = estrai_risorse_pagina(html, url)
                        all_pdfs.extend(pdfs)
                        all_imgs.extend(imgs)
                        all_texts.append(txt)

                        for sub in sub_links[:2]:
                            if sub not in visited:
                                visited.add(sub)
                                try:
                                    r2 = page.goto(sub, wait_until="domcontentloaded", timeout=20000)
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

            pdfs_unici = list(dict.fromkeys(all_pdfs))[:2]
            imgs_uniche = list(dict.fromkeys(all_imgs))[:10]
            print(f"[INFO] {insegna}: trovati {len(pdfs_unici)} PDF e {len(imgs_uniche)} immagini volantino.")

            risultati.append({
                "supermercato": insegna,
                "pdf_urls": pdfs_unici,
                "page_images": imgs_uniche,
                "html_snippet": "\n".join(all_texts)[:14000]
            })

        browser.close()

    return risultati


def analizza_con_gemini(supermercato: str, pdf_urls: List[str], immagini_urls: List[str], testo_pagina: str) -> Optional[VolantinoEstratto]:
    if not GEMINI_API_KEY:
        print("[ERR] GEMINI_API_KEY mancante.")
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    headers = {"User-Agent": "Mozilla/5.0"}

    prompt = f"""
    Sei un analista esperto di GDO italiana in Sicilia (Caltagirone, CAP 95041).
    Analizza il volantino/materiale promozionale del supermercato {supermercato}.
    Estrai TUTTI i prodotti in offerta appartenenti alle seguenti categorie:
    - PASTA (solo marchi famosi: Barilla, De Cecco, Garofalo, Rummo, Voiello, La Molisana, Divella, Armando)
    - DISPENSA (olio EVO, caffè, tonno, passata di pomodoro, legumi, conserve, farina, zucchero, latte UHT)
    - CASA (detersivi lavatrice, lavastoviglie, ammorbidente, carta igienica, asciugatutto)
    - DOLCI (biscotti di marca, merendine, cioccolato, creme spalmabili, panettoni/colombe)
    - VINI (vini DOC/DOCG/IGT siciliani e nazionali, spumanti, prosecco)

    Ignora prodotti freschi deperibili (ortofrutta sfusa, macelleria banco taglio, pescheria).
    Calcola con precisione formato_valore e formato_unita (es. 500 g -> formato_valore: 500, formato_unita: "g").
    Se nel materiale fornito non sono presenti offerte di prodotti con prezzi specifici, restituisci una lista offerte vuota.
    """

    contenuti = [prompt]
    allegati_multimodali = 0

    for pdf_url in pdf_urls[:2]:
        try:
            r = requests.get(pdf_url, headers=headers, timeout=20)
            if r.status_code == 200 and len(r.content) < 18_000_000:
                contenuti.append(types.Part.from_bytes(data=r.content, mime_type="application/pdf"))
                allegati_multimodali += 1
                print(f"[INFO] {supermercato}: allegato PDF ({round(len(r.content)/1024)} KB)")
        except Exception as e:
            print(f"[WARN] Download PDF fallito ({pdf_url}): {e}")

    if allegati_multimodali == 0:
        for img_url in immagini_urls[:8]:
            try:
                r = requests.get(img_url, headers=headers, timeout=12)
                ct = r.headers.get("Content-Type", "")
                if r.status_code == 200 and "image" in ct and len(r.content) > 15000:
                    mime = ct.split(";")[0].strip()
                    contenuti.append(types.Part.from_bytes(data=r.content, mime_type=mime))
                    allegati_multimodali += 1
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


def invia_notifica_telegram(schede_aggregate: List[dict]):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[INFO] Credenziali Telegram non configurate. Salto invio.")
        return

    if not schede_aggregate:
        print("[INFO] Nessun super affare oggi da inviare su Telegram.")
        return

    oggi_str = datetime.now().strftime("%d/%m/%Y")
    header = f"🛒 <b>VERE OCCASIONI CALTAGIRONE ({oggi_str})</b>\n<i>Solo dispensa, casa, dolci e vini sotto soglia reale</i>\n\n"
    messaggi = [header]
    blocco_corrente = header

    for s in schede_aggregate:
        badge_min = "🔥 <b>MINIMO STORICO!</b>\n" if s["minimo_storico"] else ""
        supermercati_str = " + ".join([f"<b>{sup}</b>" for sup in s["supermercati"]])
        riga = (
            f"{badge_min}"
            f"📦 <b>{s['marca'].upper()} - {s['prodotto']}</b> ({s['formato']})\n"
            f"💶 <b>{s['prezzo_promo']:.2f} €</b> <i>({s['prezzo_unitario']:.2f} €/{s['unita_base']})</i>\n"
            f"🏪 Dove: {supermercati_str}\n"
            f"💡 {s['motivo']}\n"
            f"📅 Valido fino al: {s['valido_fino'] or 'esaurimento scorte'}\n"
            f"━━━━━━━━━━━━━━━\n"
        )
        if len(blocco_corrente) + len(riga) > 3800:
            messaggi.append(blocco_corrente)
            blocco_corrente = riga
        else:
            blocco_corrente += riga

    if blocco_corrente != header:
        messaggi.append(blocco_corrente)

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for msg in messaggi:
        r = requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }, timeout=10)
        print(f"[INFO] Invio Telegram -> HTTP {r.status_code}")


def main():
    conn = init_db()
    volantini = recupera_link_volantini_caltagirone()
    schede_map = {}
    oggi_iso = date.today().isoformat()

    for v in volantini:
        insegna = v["supermercato"]
        estratto = analizza_con_gemini(insegna, v["pdf_urls"], v["page_images"], v["html_snippet"])
        if not estratto:
            continue

        for item in estratto.offerte:
            p_unit, u_base = calcola_prezzo_unitario(item.formato_valore, item.formato_unita, item.prezzo_promo)
            chiave = genera_chiave_normalizzata(item.marca, item.prodotto, item.formato_valore, item.formato_unita, item.prezzo_promo)

            conn.execute("""
                INSERT INTO storico (chiave_prodotto, marca, prodotto, categoria, supermercato, prezzo_promo, prezzo_unitario, unita_base, data_rilevazione, valido_fino)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (chiave, item.marca, item.prodotto, item.categoria, insegna, item.prezzo_promo, p_unit, u_base, oggi_iso, estratto.valido_fino))

            valido, priorita, motivo, is_min = valuta_convenienza(item, p_unit, u_base, conn)
            if not valido:
                continue

            if chiave not in schede_map:
                schede_map[chiave] = {
                    "id": chiave,
                    "categoria": item.categoria.upper(),
                    "marca": item.marca,
                    "prodotto": item.prodotto,
                    "formato": f"{int(item.formato_valore) if item.formato_valore.is_integer() else item.formato_valore} {item.formato_unita}",
                    "prezzo_promo": item.prezzo_promo,
                    "prezzo_unitario": p_unit,
                    "unita_base": u_base,
                    "supermercati": [insegna],
                    "priorita": priorita,
                    "motivo": motivo,
                    "minimo_storico": is_min,
                    "valido_fino": estratto.valido_fino or "N/D"
                }
            else:
                if insegna not in schede_map[chiave]["supermercati"]:
                    schede_map[chiave]["supermercati"].append(insegna)
                schede_map[chiave]["minimo_storico"] = schede_map[chiave]["minimo_storico"] or is_min

    conn.commit()
    conn.close()

    schede_ordinate = sorted(
        schede_map.values(),
        key=lambda x: (x["priorita"], not x["minimo_storico"], x["prezzo_unitario"])
    )

    output_dashboard = {
        "ultimo_aggiornamento": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "citta": "Caltagirone (95041)",
        "totale_offerte": len(schede_ordinate),
        "offerte": schede_ordinate
    }
    with open(DOCS_DIR / "offerte.json", "w", encoding="utf-8") as f:
        json.dump(output_dashboard, f, ensure_ascii=False, indent=2)

    invia_notifica_telegram(schede_ordinate)
    print(f"[OK] Elaborazione completata. Trovate {len(schede_ordinate)} vere occasioni.")


if __name__ == "__main__":
    main()
