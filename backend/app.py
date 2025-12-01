from fastapi import FastAPI, Request, Response
import os
import json
import requests
import sqlite3
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI
from twilio.rest import Client as TwilioClient

# ---- .env-lataus ja peruspolut ----

BASE_DIR = Path(__file__).resolve().parent
env_path = BASE_DIR / ".env"
print("ENV PATH:", env_path, "EXISTS:", env_path.exists())

load_dotenv(env_path)

print("DEBUG SMS FROM:", os.getenv("TWILIO_SMS_FROM"))
print("DEBUG SMS TO:", os.getenv("NOTIFY_SMS_TO"))

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

app = FastAPI()

DB_PATH = BASE_DIR / "voicemail.db"


# ---- Tietokannan alustus ----

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS voicemails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT,
            from_number TEXT,
            to_number TEXT,
            recording_url TEXT,
            transcript TEXT,
            analysis_json TEXT,
            category TEXT,
            urgency TEXT
        )
        """
    )
    conn.commit()
    conn.close()
    print("DB initialized at:", DB_PATH)


init_db()


# ---- GPT-analyysi ----

def analyze_voicemail(transcript_text: str) -> dict:
    """
    Käyttää GPT:tä tiivistämään vastaajaviestin.
    Palauttaa dictin, jossa summary, category, urgency, action_suggestion, language.
    """

    prompt = f"""
Olet työkalu, joka analysoi puhelinvastaajaviestejä.

Lue alla oleva transkriptio ja palauta VAIN seuraava JSON-rakenne:

{{
  "summary": "1–3 lauseen tiivistelmä viestistä suomeksi",
  "category": "booking_request | cancellation | reschedule | question | complaint | sales | other",
  "urgency": "low | medium | high",
  "action_suggestion": "Selkeä suositus mitä yrittäjän tulee tehdä viestin perusteella",
  "language": "FI tai EN tms."
}}

Älä käytä ```-koodiblokkeja, älä lisää mitään muuta tekstiä.
Palauta vain pelkkä JSON-objekti.

Transkriptio:
\"\"\"{transcript_text}\"\"\"
"""

    resp = client.responses.create(
        model="gpt-4.1-mini",
        input=prompt
    )

    text = resp.output_text.strip()

    # Varotoimi: jos GPT kuitenkin laittaa ```json-tyylisen kääreen
    if text.startswith("```"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start:end + 1]

    try:
        data = json.loads(text)
    except Exception:
        print("GPT ei antanut puhdasta JSONia, raakavastaus:")
        print(text)
        data = {"raw": text}

    return data


# ---- SMS-ilmoitus Twiliolla ----

def send_sms_notification(call_from: str, transcript_text: str, analysis: dict):
    """
    Lähettää SMS-ilmoituksen yrittäjälle / sinulle.
    Käyttää Twilion SMS-APIa.
    """

    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    sms_from = os.getenv("TWILIO_SMS_FROM")
    sms_to = os.getenv("NOTIFY_SMS_TO")

    if not sid or not token or not sms_from or not sms_to:
        print("SMS asetuksia puuttuu (.env), ei lähetetä viestiä.")
        return

    twilio_client = TwilioClient(sid, token)

    summary = analysis.get("summary") if analysis and isinstance(
        analysis, dict) else None
    action = analysis.get("action_suggestion") if analysis and isinstance(
        analysis, dict) else None

    # Turvavarmistus: jos analyysi puuttuu, käytä transkription alkua
    if not summary:
        summary = (transcript_text or "").strip()
        if len(summary) > 140:
            summary = summary[:137] + "..."

    body_lines = [
        f"Uusi vastaajaviesti numerosta {call_from or 'tuntematon'}:",
        summary
    ]
    if action:
        body_lines.append(f"Suositus: {action}")

    body = "\n".join(body_lines)

    try:
        msg = twilio_client.messages.create(
            body=body,
            from_=sms_from,
            to=sms_to
        )
        print("SMS lähetetty, SID:", msg.sid)
    except Exception as e:
        print("Virhe SMS:n lähetyksessä:", e)


# ---- Tallennus SQLite-tietokantaan ----

def save_voicemail_to_db(call_from: str, call_to: str, recording_url: str,
                         transcript_text: str, analysis: dict):
    """
    Tallentaa viestin tiedot voicemail.db-tiedostoon.
    """

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    created_at = datetime.utcnow().isoformat()

    analysis_json = json.dumps(analysis) if analysis else None
    category = None
    urgency = None
    if isinstance(analysis, dict):
        category = analysis.get("category")
        urgency = analysis.get("urgency")

    cur.execute(
        """
        INSERT INTO voicemails (
            created_at,
            from_number,
            to_number,
            recording_url,
            transcript,
            analysis_json,
            category,
            urgency
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            created_at,
            call_from,
            call_to,
            recording_url,
            transcript_text,
            analysis_json,
            category,
            urgency
        )
    )

    conn.commit()
    conn.close()
    print("Voicemail tallennettu tietokantaan:", created_at, call_from)


# ---- Pieni listausendpointi testaamista varten ----

@app.get("/voicemails")
async def list_voicemails(limit: int = 20):
    """
    Palauttaa viimeisimmät vastaajaviestit testimielessä.
    EI suojauksia – vain dev-käyttöön.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, created_at, from_number, to_number, category, urgency, transcript
        FROM voicemails
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,)
    )
    rows = cur.fetchall()
    conn.close()

    result = []
    for row in rows:
        vid, created_at, from_number, to_number, category, urgency, transcript = row
        result.append({
            "id": vid,
            "created_at": created_at,
            "from": from_number,
            "to": to_number,
            "category": category,
            "urgency": urgency,
            "transcript": transcript,
        })

    return {"items": result}


# ---- Favicon (hiljennetään selaimen 404) ----

@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)


# ---- GPT-testireitti ----

@app.get("/gpt-test")
async def gpt_test():
    """
    Testaa GPT-analyysiä feikillä tekstillä.
    """
    fake_text = """
    Moi, tässä Matti. Haluaisin varata ajan kahdelle ihmiselle
    ensi viikon tiistaina tai keskiviikkona. Voitteko soittaa takaisin?
    """

    analysis = analyze_voicemail(fake_text)

    return {
        "transcript": fake_text,
        "analysis": analysis
    }


# ---- CATCH-ALL Twilio-webhookeille ----

@app.api_route("/{full_path:path}", methods=["GET", "POST", "HEAD", "OPTIONS"])
async def catch_all(full_path: str, request: Request):
    """
    Yleisreitti:
    - ottaa vastaan Twilion webhookin (esim. POST / tai POST /twilio/voicemail-complete)
    - jos datassa on RecordingUrl -> lataa äänen, transkriboi, analysoi,
      lähettää SMS:n ja tallentaa tietokantaan.
    """

    print("CATCH-ALL HIT:", request.method, request.url, "PATH:", full_path)

    # Kerää parametrit
    if request.method == "POST":
        try:
            form = await request.form()
            data = dict(form)
        except Exception as e:
            print("Virhe POST form-datassa:", e)
            data = {}
    else:
        data = dict(request.query_params)

    print("CATCH-ALL DATA:", data)

    recording_url = data.get("RecordingUrl")
    call_from = data.get("From")
    call_to = data.get("To")

    transcript_text = None
    analysis = None

    if recording_url:
        try:
            print("Ladataan äänitiedosto Twiliosta...")

            twilio_sid = os.getenv("TWILIO_ACCOUNT_SID")
            twilio_token = os.getenv("TWILIO_AUTH_TOKEN")

            print("DEBUG TWILIO SID:", twilio_sid)
            print("DEBUG TWILIO TOKEN LEN:", len(
                twilio_token) if twilio_token else None)

            audio_url = recording_url

            wav_resp = requests.get(audio_url, auth=(twilio_sid, twilio_token))
            wav_resp.raise_for_status()
            wav_data = wav_resp.content

            filename = "incoming_twilio.wav"
            with open(filename, "wb") as f:
                f.write(wav_data)

            print("Ääni tallennettu:", filename)

            # Whisper-transkriptio
            print("Ajetaan Whisper-transkriptio...")
            with open(filename, "rb") as audio:
                transcript = client.audio.transcriptions.create(
                    model="gpt-4o-transcribe",
                    file=audio
                )

            transcript_text = transcript.text
            print("Transkriptio:", transcript_text)

            # GPT-yhteenveto
            print("Ajetaan GPT-analyysi...")
            analysis = analyze_voicemail(transcript_text)
            print("Analyysi:", analysis)

            # 🔔 Lähetä SMS-ilmoitus
            try:
                send_sms_notification(call_from, transcript_text, analysis)
            except Exception as e:
                print("Virhe send_sms_notification-funktiossa:", e)

            # 💾 Tallenna tietokantaan
            try:
                save_voicemail_to_db(call_from, call_to,
                                     recording_url, transcript_text, analysis)
            except Exception as e:
                print("Virhe save_voicemail_to_db-funktiossa:", e)

        except Exception as e:
            print("Virhe äänen latauksessa / transkriptiossa / analyysissä:", e)

    # Palautetaan Twiliolle JSON (Twilioa kiinnostaa lähinnä status code 200)
    return {
        "route": full_path,
        "status": "ok",
        "method": request.method,
        "from": call_from,
        "to": call_to,
        "recording_url": recording_url,
        "transcript": transcript_text,
        "analysis": analysis,
        "raw_params": data
    }
