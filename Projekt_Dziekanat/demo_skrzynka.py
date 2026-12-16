import base64
import difflib
import io
import json
import os
import smtplib
from datetime import datetime
from email.message import EmailMessage

import cv2
import numpy as np
from flask import Flask, redirect, render_template_string, request, url_for
from google import genai
from google.genai import types
from PIL import Image, ImageOps

# ==========================================
# ŚCIEŻKI I STAŁE
# ==========================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BAZA_FILE = os.path.join(BASE_DIR, "baza.json")
KLUCZE_FILE = os.path.join(BASE_DIR, "klucze.json")

MODELE = ['gemini-3.1-flash-lite', 'gemini-3.8-flash']

MAX_WIDTH = 1600
FUZZY_CUTOFF = 0.72

app = Flask(__name__)
HISTORY = []


# ==========================================
# WCZYTYWANIE KLUCZY I BAZY KONTAKTÓW
# ==========================================
def load_klucze() -> dict:
    default_klucze = {
        "gemini_api_key": "TWOJ_KLUCZ_GEMINI_API",
        "smtp": {
            "dry_run": True,
            "server": "smtp.gmail.com",
            "port": 465,
            "email": "twoj_mail@gmail.com",
            "password": "twoje_haslo_aplikacji",
        },
    }
    if not os.path.exists(KLUCZE_FILE):
        with open(KLUCZE_FILE, "w", encoding="utf-8") as f:
            json.dump(default_klucze, f, ensure_ascii=False, indent=2)
        return default_klucze

    with open(KLUCZE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else default_klucze


def load_baza() -> dict:
    if not os.path.exists(BAZA_FILE):
        default_baza = {
            "Wiktor Matusik": "wiktor.matusik2000@gmail.com",
            "JAN KOWALSKI": "jan.kowalski@example.com",
            "_ADMIN": "admin@example.com",
        }
        with open(BAZA_FILE, "w", encoding="utf-8") as f:
            json.dump(default_baza, f, ensure_ascii=False, indent=2)
        return default_baza

    with open(BAZA_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def save_baza(data: dict) -> None:
    with open(BAZA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def find_best_match_in_baza(detected_name: str, baza_dict: dict, cutoff: float = FUZZY_CUTOFF):
    if not detected_name:
        return "NIEZNANA OSOBA", "brak_w_bazie@domena.com", False, 0.0

    cleaned = " ".join(detected_name.strip().upper().split())
    if cleaned in ("", "NIEZNANA OSOBA", "BRAK", "NONE", "NULL"):
        return "NIEZNANA OSOBA", "brak_w_bazie@domena.com", False, 0.0

    people_baza = {
        " ".join(k.strip().upper().split()): v.strip()
        for k, v in baza_dict.items()
        if not str(k).startswith("_")
    }

    if not people_baza:
        return cleaned, "brak_w_bazie@domena.com", False, 0.0

    if cleaned in people_baza:
        return cleaned, people_baza[cleaned], False, 1.0

    best_key = None
    best_ratio = 0.0
    for key in people_baza:
        ratio = difflib.SequenceMatcher(None, cleaned, key).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_key = key

    if best_key and best_ratio >= cutoff:
        return best_key, people_baza[best_key], True, best_ratio

    return cleaned, "brak_w_bazie@domena.com", False, best_ratio


# ==========================================
# OBRAZ, GEMINI (TYP + PRIORYTET 1-5) I SMTP
# ==========================================
def prepare_image_bytes(raw_bytes: bytes, rotate_deg: int = 0) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as pil_img:
        pil_img = ImageOps.exif_transpose(pil_img).convert("RGB")
        if rotate_deg in (90, 180, 270):
            pil_img = pil_img.rotate(-rotate_deg, expand=True)

        w, h = pil_img.size
        if w > MAX_WIDTH:
            new_h = int(h * (MAX_WIDTH / w))
            pil_img = pil_img.resize((MAX_WIDTH, new_h), Image.Resampling.LANCZOS)

        cv_img = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
        ok, encoded = cv2.imencode(".jpg", cv_img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        if ok:
            return encoded.tobytes()

        buf = io.BytesIO()
        pil_img.save(buf, format="JPEG", quality=88)
        return buf.getvalue()


def analyze_document_with_gemini(image_bytes: bytes) -> dict:
    klucze = load_klucze()
    api_key = str(klucze.get("gemini_api_key", "")).strip()
    if not api_key or api_key == "TWOJ_KLUCZ_GEMINI_API":
        raise RuntimeError("Uzupełnij 'gemini_api_key' w pliku klucze.json.")

    client = genai.Client(api_key=api_key)
    prompt = (
        "Przeanalizuj zdjęcie zawartości skrytki pocztowej/biurowej. Obraz może być obrócony.\n"
        "Rozpoznaj dokładnie co znajduje się na zdjęciu (np. koperta/list, pismo urzędowe, faktura, "
        "wypełniony wniosek, pusty formularz do wypełnienia, notatka, ulotka) oraz oceń priorytet od 1 do 5.\n\n"
        "Skala priorytetu (1-5, gdzie 5 to najwyższy):\n"
        "5 - Bardzo pilne (pismo urzędowe, sądowe, wezwanie, list polecony, faktura/rachunek do zapłaty)\n"
        "4 - Ważne (umowa, pismo firmowe, dokument wymagający podpisu lub decyzji)\n"
        "3 - Standardowe (zwykły list, koperta, standardowa korespondencja lub wypełniony formularz)\n"
        "2 - Niski priorytet (pusty formularz/druk do pobrania, ogłoszenie, informacja ogólna)\n"
        "1 - Najniższy priorytet (ulotka reklamowa, katalog, spam lub nieczytelny/pusty kadr)\n\n"
        "Zwróć wynik WYŁĄCZNIE jako czysty obiekt JSON (bez znaczników ```json) z kluczami:\n"
        '{\n'
        '  "kategoria": "OSOBA" | "PUSTY_FORMULARZ" | "LIST_BEZ_ADRESATA" | "BRAK",\n'
        '  "typ_dokumentu": "krótka nazwa, np. List (koperta), Faktura, Pismo urzędowe, Pusty wniosek",\n'
        '  "osoba": "IMIĘ NAZWISKO lub pusty string jeśli brak na zdjęciu",\n'
        '  "priorytet": liczba całkowita 1-5,\n'
        '  "powod_priorytetu": "krótkie zdanie po polsku wyjaśniające ocenę"\n'
        '}'
    )

    last_error = None
    for model_name in MODELE:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                ),
            )
            raw = (response.text or "").strip()
            if not raw:
                continue

            # Usunięcie ewentualnych bloków ```json jeśli model je dodał
            if raw.startswith("```"):
                raw = raw.strip("`").replace("json", "", 1).strip()

            parsed = json.loads(raw)

            kategoria = str(parsed.get("kategoria", "BRAK")).strip().upper()
            typ_dok = str(parsed.get("typ_dokumentu", "Nieznany dokument")).strip()
            osoba = str(parsed.get("osoba", "")).strip()
            powod = str(parsed.get("powod_priorytetu", "")).strip()

            try:
                priorytet = int(parsed.get("priorytet", 3))
                priorytet = max(1, min(5, priorytet))
            except (ValueError, TypeError):
                priorytet = 3

            return {
                "kategoria": kategoria,
                "typ_dokumentu": typ_dok or "Dokument",
                "osoba": osoba,
                "priorytet": priorytet,
                "powod": powod,
                "model": model_name,
            }
        except Exception as e:
            last_error = e

    raise RuntimeError(f"Wszystkie modele zawiodły: {last_error}")


def send_email_notification(to_email: str, subject: str, body: str) -> str:
    klucze = load_klucze()
    smtp_cfg = klucze.get("smtp", {})

    if smtp_cfg.get("dry_run", True):
        return f"[DRY_RUN] Symulacja wysyłki do: {to_email} | Temat: {subject}"

    smtp_server = smtp_cfg.get("server", "smtp.gmail.com")
    smtp_port = int(smtp_cfg.get("port", 465))
    smtp_email = smtp_cfg.get("email", "")
    smtp_password = smtp_cfg.get("password", "")

    if not smtp_email or not smtp_password:
        raise RuntimeError("Brak 'email' lub 'password' w sekcji 'smtp' w pliku klucze.json.")

    msg = EmailMessage()
    msg["From"] = smtp_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=20) as server:
            server.login(smtp_email, smtp_password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_server, smtp_port, timeout=20) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(smtp_email, smtp_password)
            server.send_message(msg)

    return f"Wysłano prawdziwy e-mail do: {to_email}"


# ==========================================
# SZABLON STRONY WWW
# ==========================================
HTML_TEMPLATE = """
<!doctype html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Demo Skrytki AI — Typ i Priorytet (1-5)</title>
  <style>
    body {
      font-family: system-ui, -apple-system, sans-serif;
      background: #f1f5f9;
      color: #1e293b;
      margin: 0;
      padding: 24px;
    }
    .container { max-width: 1080px; margin: 0 auto; }
    h1 { color: #0f172a; margin-top: 0; }
    h2 { color: #1e293b; margin-top: 0; font-size: 1.2rem; }
    .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
    @media (max-width: 820px) { .grid { grid-template-columns: 1fr; } }
    .card {
      background: #ffffff;
      border: 1px solid #cbd5e1;
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 20px;
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.06);
    }
    label { display: block; margin-bottom: 6px; font-weight: 600; color: #334155; }
    input[type="file"], select, textarea {
      width: 100%;
      box-sizing: border-box;
      background: #f8fafc;
      color: #0f172a;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      padding: 10px;
      margin-bottom: 14px;
    }
    input[type="file"]:focus, select:focus, textarea:focus {
      outline: none;
      border-color: #2563eb;
      background: #ffffff;
    }
    textarea { font-family: monospace; min-height: 150px; }
    code {
      background: #e2e8f0;
      color: #0f172a;
      padding: 2px 5px;
      border-radius: 4px;
      font-size: 0.9em;
    }
    button {
      background: #2563eb;
      color: #ffffff;
      border: none;
      border-radius: 8px;
      padding: 10px 18px;
      font-weight: 600;
      cursor: pointer;
    }
    button:hover { background: #1d4ed8; }
    .btn-send { background: #059669; }
    .btn-send:hover { background: #047857; }
    .alert {
      background: #e0f2fe;
      color: #0c4a6e;
      border: 1px solid #bae6fd;
      border-left: 4px solid #0284c7;
      padding: 12px 16px;
      border-radius: 8px;
      margin-bottom: 20px;
    }
    .alert.err {
      background: #fee2e2;
      color: #7f1d1d;
      border-color: #fecaca;
      border-left-color: #dc2626;
    }
    .badge {
      display: inline-block;
      padding: 3px 8px;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 700;
      margin-right: 4px;
    }
    .b-person { background: #dbeafe; color: #1e40af; border: 1px solid #bfdbfe; }
    .b-form { background: #fef3c7; color: #92400e; border: 1px solid #fde68a; }
    .b-letter { background: #ede9fe; color: #5b21b6; border: 1px solid #ddd6fe; }
    .b-none { background: #e2e8f0; color: #334155; border: 1px solid #cbd5e1; }
    .b-doc { background: #ccfbf1; color: #115e59; border: 1px solid #99f6e4; }

    /* Kolory priorytetów 1-5 dopasowane do jasnego motywu */
    .prio-5 { background: #dc2626; color: #ffffff; }
    .prio-4 { background: #ea580c; color: #ffffff; }
    .prio-3 { background: #d97706; color: #ffffff; }
    .prio-2 { background: #0284c7; color: #ffffff; }
    .prio-1 { background: #64748b; color: #ffffff; }

    .item {
      display: flex;
      gap: 16px;
      border-top: 1px solid #e2e8f0;
      padding-top: 16px;
      margin-top: 16px;
      align-items: flex-start;
    }
    .item img {
      width: 155px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: #f8fafc;
    }
    .meta { flex: 1; font-size: 14px; line-height: 1.55; color: #334155; }
    .meta strong { color: #0f172a; }
  </style>
</head>
<body>
  <div class="container">
    <h1>Demo Skrytki AI — Typ dokumentu i priorytet (1–5)</h1>

    {% if message %}
      <div class="alert {{ 'err' if is_error else '' }}">{{ message }}</div>
    {% endif %}

    <div class="grid">
      <div class="card">
        <h2>1. Skanuj zdjęcie dokumentu</h2>
        <form action="{{ url_for('scan') }}" method="post" enctype="multipart/form-data">
          <label for="photo">Wybierz zdjęcie (JPG / PNG):</label>
          <input type="file" id="photo" name="photo" accept="image/*" required>

          <label for="rotate">Dodatkowy obrót zdjęcia:</label>
          <select id="rotate" name="rotate">
            <option value="0">0° (automatycznie z EXIF)</option>
            <option value="90">90° w prawo</option>
            <option value="180">180°</option>
            <option value="270">270° (90° w lewo)</option>
          </select>

          <button type="submit">Analizuj przez Gemini</button>
        </form>
      </div>

      <div class="card">
        <h2>2. Baza kontaktów (baza.json)</h2>
        <form action="{{ url_for('update_baza') }}" method="post">
          <label for="baza_json">Edytuj JSON (<code>_ADMIN</code> odbiera puste formularze i listy bez adresata):</label>
          <textarea id="baza_json" name="baza_json">{{ baza_text }}</textarea>
          <button type="submit">Zapisz baza.json</button>
        </form>
      </div>
    </div>

    <div class="card">
      <h2>3. Kolejka / Wyniki skanowania (Tryb SMTP: {{ 'DRY_RUN (symulacja)' if dry_run else 'LIVE (prawdziwe maile)' }})</h2>
      {% if not history %}
        <p style="color:#94a3b8;">Brak zeskanowanych zdjęć. Wgraj plik powyżej, aby przetestować rozpoznawanie typu i priorytetu.</p>
      {% endif %}

      {% for item in history %}
        <div class="item">
          <img src="data:image/jpeg;base64,{{ item.thumb_b64 }}" alt="Podgląd">
          <div class="meta">
            <div style="margin-bottom: 4px;">
              <span class="badge prio-{{ item.priorytet }}">PRIORYTET {{ item.priorytet }}/5</span>
              <span class="badge b-doc">{{ item.typ_dokumentu }}</span>

              {% if item.kategoria == 'OSOBA' %}
                <span class="badge b-person">OSOBA</span>
              {% elif item.kategoria == 'PUSTY_FORMULARZ' %}
                <span class="badge b-form">PUSTY FORMULARZ</span>
              {% elif item.kategoria == 'LIST_BEZ_ADRESATA' %}
                <span class="badge b-letter">LIST / KOPERTA</span>
              {% else %}
                <span class="badge b-none">INNE / BRAK</span>
              {% endif %}

              <strong>{{ item.display_name }}</strong> • <small>{{ item.timestamp }} ({{ item.model }})</small>
            </div>

            {% if item.powod %}
              <div style="color:#cbd5e1;">Ocena AI: <em>{{ item.powod }}</em></div>
            {% endif %}
            <div>Surowy odczyt osoby: <code>{{ item.raw_osoba or '—' }}</code></div>
            <div>Dopasowany e-mail: <strong>{{ item.email }}</strong> (ratio: {{ item.ratio }})</div>
            <div>Status wysyłki: <em>{{ item.mail_status }}</em></div>

            {% if item.can_send %}
              <form action="{{ url_for('send_item', idx=loop.index0) }}" method="post" style="margin-top:8px;">
                <button type="submit" class="btn-send">Wyślij powiadomienie teraz</button>
              </form>
            {% endif %}
          </div>
        </div>
      {% endfor %}
    </div>
  </div>
</body>
</html>
"""


# ==========================================
# ENDPOINTY FLASK
# ==========================================
@app.route("/", methods=["GET"])
def index():
    klucze = load_klucze()
    baza = load_baza()
    baza_text = json.dumps(baza, ensure_ascii=False, indent=2)
    msg = request.args.get("msg", "")
    err = request.args.get("err", "0") == "1"
    dry_run = klucze.get("smtp", {}).get("dry_run", True)
    return render_template_string(
        HTML_TEMPLATE,
        baza_text=baza_text,
        history=HISTORY,
        dry_run=dry_run,
        message=msg,
        is_error=err,
    )


@app.route("/update-baza", methods=["POST"])
def update_baza():
    raw_json = request.form.get("baza_json", "")
    try:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            raise ValueError("JSON musi być słownikiem klucz: wartość.")
        save_baza(parsed)
        return redirect(url_for("index", msg="Zapisano poprawnie plik baza.json."))
    except Exception as e:
        return redirect(url_for("index", msg=f"Błąd składni JSON w baza.json: {e}", err="1"))


@app.route("/scan", methods=["POST"])
def scan():
    file = request.files.get("photo")
    if not file or not file.filename:
        return redirect(url_for("index", msg="Nie wybrano żadnego pliku.", err="1"))

    try:
        rotate_deg = int(request.form.get("rotate", 0))
    except ValueError:
        rotate_deg = 0

    try:
        raw_bytes = file.read()
        processed_bytes = prepare_image_bytes(raw_bytes, rotate_deg=rotate_deg)
        thumb_b64 = base64.b64encode(processed_bytes).decode("ascii")

        ai_res = analyze_document_with_gemini(processed_bytes)
        baza = load_baza()

        kategoria = ai_res["kategoria"]
        typ_dok = ai_res["typ_dokumentu"]
        osoba_raw = ai_res["osoba"]
        priorytet = ai_res["priorytet"]
        powod = ai_res["powod"]

        if kategoria == "PUSTY_FORMULARZ":
            display_name = f"Pusty druk ({typ_dok})"
            email = baza.get("_ADMIN", "brak_w_bazie@domena.com")
            ratio_str = "—"
            subject = f"[Priorytet {priorytet}/5] Pusty formularz w skrytce: {typ_dok}"
            body = (
                f"W skrytce pojawił się pusty dokument do wypełnienia: {typ_dok}.\n"
                f"Priorytet: {priorytet}/5 ({powod})."
            )
            can_send = email != "brak_w_bazie@domena.com"

        elif kategoria == "LIST_BEZ_ADRESATA":
            display_name = f"Przesyłka bez widocznego nazwiska ({typ_dok})"
            email = baza.get("_ADMIN", "brak_w_bazie@domena.com")
            ratio_str = "—"
            subject = f"[Priorytet {priorytet}/5] Nowy list / przesyłka w skrytce"
            body = (
                f"W skrytce wykryto przesyłkę ({typ_dok}), ale na zdjęciu nie widać danych adresata.\n"
                f"Priorytet: {priorytet}/5 ({powod})."
            )
            can_send = email != "brak_w_bazie@domena.com"

        elif kategoria == "OSOBA" and osoba_raw:
            person, email, is_fuzzy, ratio = find_best_match_in_baza(osoba_raw, baza)
            display_name = f"{person} {'(fuzzy)' if is_fuzzy else ''}".strip()
            ratio_str = f"{ratio:.2f}"
            subject = f"[Priorytet {priorytet}/5] {typ_dok} w skrytce"
            body = (
                f"Cześć {person.title()},\n\n"
                f"W skrytce czeka na Ciebie dokument: {typ_dok}.\n"
                f"Priorytet: {priorytet}/5 ({powod})."
            )
            can_send = email != "brak_w_bazie@domena.com"

        else:
            display_name = f"NIEZNANA OSOBA ({typ_dok})"
            email = "brak_w_bazie@domena.com"
            ratio_str = "0.00"
            subject = ""
            body = ""
            can_send = False

        HISTORY.insert(0, {
            "timestamp": datetime.now().strftime("%H:%M:%S"),
            "model": ai_res["model"],
            "kategoria": kategoria,
            "typ_dokumentu": typ_dok,
            "priorytet": priorytet,
            "powod": powod,
            "raw_osoba": osoba_raw,
            "display_name": display_name,
            "email": email,
            "ratio": ratio_str,
            "subject": subject,
            "body": body,
            "can_send": can_send,
            "mail_status": "Oczekuje na kliknięcie wysyłki",
            "thumb_b64": thumb_b64,
        })

        return redirect(url_for("index", msg=f"Przeanalizowano {file.filename}: {typ_dok} (Priorytet {priorytet}/5)"))
    except Exception as e:
        return redirect(url_for("index", msg=f"Błąd podczas analizy: {e}", err="1"))


@app.route("/send/<int:idx>", methods=["POST"])
def send_item(idx: int):
    if 0 <= idx < len(HISTORY):
        item = HISTORY[idx]
        if item.get("can_send"):
            try:
                status = send_email_notification(item["email"], item["subject"], item["body"])
                item["mail_status"] = status
                return redirect(url_for("index", msg=status))
            except Exception as e:
                item["mail_status"] = f"Błąd SMTP: {e}"
                return redirect(url_for("index", msg=f"Błąd SMTP: {e}", err="1"))
    return redirect(url_for("index"))


if __name__ == "__main__":
    load_klucze()
    app.run(host="127.0.0.1", port=5000, debug=True)