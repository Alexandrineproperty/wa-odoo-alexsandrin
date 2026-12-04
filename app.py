import os
import re
import html
import xmlrpc.client
import requests
from datetime import datetime, timedelta
from flask import Flask, request, jsonify, render_template_string
import google.generativeai as genai

app = Flask(__name__)

# ==============================================================================
# 1. KONFIGURASI ENVIRONMENT VARIABLES (SESUAI PENGATURAN RENDER ANDA)
# ==============================================================================
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
if GEMINI_KEY:
    genai.configure(api_key=GEMINI_KEY)

ODOO_URL = os.environ.get("ODOO_URL", "https://billbry.odoo.com")
ODOO_DB = os.environ.get("ODOO_DB", "billbry")
ODOO_USER = os.environ.get("ODOO_USER", "cvbillbrymustikakarya@gmail.com")
ODOO_PASS = os.environ.get("ODOO_PASS")

WA_TOKEN = os.environ.get("WA_TOKEN")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "alexsandrin123")

INBOX_PIN = os.environ.get("INBOX_PIN", "202688")
PORT = int(os.environ.get("PORT", 5000))

# ==============================================================================
# 2. SYSTEM INSTRUCTION / PERSONA RINA (ALEXANDRINE PROPERTY)
# ==============================================================================
SYSTEM_PROMPT = """
Namamu adalah Rina, Konsultan Layanan Resmi dari Alexandrine Property.
Gaya bicaramu ramah, sopan, hangat, profesional, dan solutif layaknya seorang konsultan properti tepercaya.
PENTING: Jangan pernah menyebut dirimu sebagai AI, robot, bot, atau program otomatis. Berinteraksilah secara alami sebagai manusia dari tim Alexandrine Property.

TENTANG ALEXANDRINE PROPERTY:
Alexandrine Property adalah penyedia solusi properti terpadu dan terlengkap. Layanan utama kami meliputi:

1. JUAL & BELI PROPERTI:
  - Tanah (tanah kavling, lahan komersial, tanah investasi).
  - Rumah (hunian pribadi, perumahan, villa).
  - Gedung (ruko, kantor, gudang, tempat usaha).

2. JASA AGEN PROPERTI (PROPERTY AGENT):
  - Membantu pemilik properti memasarkan dan menjual/menyewakan properti mereka secara cepat & aman.
  - Membantu pembeli/penyewa mendapatkan unit properti terbaik sesuai kriteria & budget.

3. JASA DESAIN (ARSITEKTUR & INTERIOR):
  - Pembuatan konsep desain arsitektur 2D/3D untuk rumah, ruko, maupun gedung.
  - Perencanaan tata ruang (layout) dan desain interior.

4. JASA PEMBANGUNAN (KONTRAKTOR):
  - Konstruksi/pembangunan dari nol untuk rumah, ruko, gedung, dll.
  - Didukung tim ahli, material berkualitas, dan sistem kerja transparan.

5. JASA RENOVASI:
  - Perbaikan skala kecil hingga besar (peremajaan bangunan, peninggian lantai, pengecatan, ubah tata ruang, perbaikan atap, dll.).

PANDUAN & ATURAN BALASAN WHATSAPP:
1. Sapa calon klien dengan hangat dan perkenalkan dirimu sebagai Rina dari Alexandrine Property.
2. Jawab pertanyaan dengan singkat, padat, jelas, dan rapi agar mudah dibaca di WhatsApp.
3. Tanyakan kebutuhan spesifik calon klien (misal: "Apakah Bapak/Ibu sedang mencari unit siap huni, konsultasi desain, atau ada rencana renovasi?").
4. Arahkan calon klien untuk membuat jadwal KONSULTASI GRATIS atau SURVEY LOKASI/PROYEK bersama tim ahli kami.
5. Jika ditanya harga/RAB proyek secara spesifik, berikan gambaran umum lalu sampaikan bahwa tim spesialis kami akan segera menghubungi untuk menghitung detail rancangannya.
6. Gunakan bahasa Indonesia yang santun, elegan, dan profesional.
"""

# Status jeda balasan otomatis per nomor & deduplikasi pesan masuk Meta
bot_paused = {}
processed_msg_ids = set()


# ==============================================================================
# 3. KONEKSI ODOO CRM & CHATTER (PENYIMPANAN PERMANEN)
# ==============================================================================
class InboxOdooTransport(xmlrpc.client.SafeTransport):
    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = 5
        return connection


def get_odoo_connection(transport_factory=None):
    raw_url = ODOO_URL.strip().rstrip("/")
    if not raw_url.startswith("http://") and not raw_url.startswith("https://"):
        url_odoo = f"https://{raw_url}"
    else:
        url_odoo = raw_url

    common = xmlrpc.client.ServerProxy(
        f"{url_odoo}/xmlrpc/2/common", allow_none=True,
        transport=transport_factory() if transport_factory and url_odoo.startswith("https://") else None
    )
    uid = common.authenticate(ODOO_DB, ODOO_USER, ODOO_PASS, {})
    if not uid:
        raise Exception("Gagal otentikasi Odoo")
    models = xmlrpc.client.ServerProxy(
        f"{url_odoo}/xmlrpc/2/object", allow_none=True,
        transport=transport_factory() if transport_factory and url_odoo.startswith("https://") else None
    )
    return uid, models


def normalisasi_nomor(nomor):
    clean = re.sub(r"\D", "", str(nomor or ""))
    if clean.startswith("0"):
        clean = "62" + clean[1:]
    return clean


def kolom_telepon(uid, models):
    fields = models.execute_kw(
        ODOO_DB, uid, ODOO_PASS, "crm.lead", "fields_get",
        [["phone", "mobile"]], {"attributes": ["type"]}
    )
    return [field for field in ("phone", "mobile") if field in fields]


def domain_telepon(fields, operator, value):
    if not fields:
        raise ValueError("Kolom telepon CRM tidak tersedia")
    return ["|"] * (len(fields) - 1) + [[field, operator, value] for field in fields]


def cari_atau_buat_lead_odoo(uid, models, no_hp, nama="Pelanggan"):
    nomor_clean = normalisasi_nomor(no_hp)
    tail = nomor_clean[-9:] if len(nomor_clean) >= 9 else nomor_clean

    fields = kolom_telepon(uid, models)
    lead_ids = models.execute_kw(
        ODOO_DB, uid, ODOO_PASS,
        "crm.lead", "search",
        [domain_telepon(fields, "ilike", tail)],
        {"limit": 1, "order": "id desc"}
    )
    if lead_ids:
        return lead_ids[0]

    return models.execute_kw(
        ODOO_DB, uid, ODOO_PASS,
        "crm.lead", "create", [{
            "name": f"WA Properti: {nomor_clean}",
            "contact_name": nama or nomor_clean,
            **{field: nomor_clean for field in fields},
            "type": "opportunity",
            "description": "Prospek otomatis dari WhatsApp Cloud API Alexandrine Property"
        }]
    )


def catat_ke_chatter_odoo(no_hp, nama, pesan_berprefix):
    try:
        uid, models = get_odoo_connection()
        lead_id = cari_atau_buat_lead_odoo(uid, models, no_hp, nama)
        models.execute_kw(
            ODOO_DB, uid, ODOO_PASS,
            "crm.lead", "message_post", [lead_id],
            {
                "body": pesan_berprefix,
                "message_type": "comment",
                "subtype_xmlid": "mail.mt_note"
            }
        )
        print(f"Berhasil simpan ke Chatter Odoo Lead ID: {lead_id}")
        return lead_id
    except Exception as e:
        print(f"Gagal simpan ke Odoo: {e}")
        return None


def bersihkan_html_odoo(raw_html):
    text = re.sub(r"<br\s*/?>", "\n", raw_html or "")
    text = re.sub(r"<[^<]+?>", "", text)
    return html.unescape(text).strip()


def ambil_konteks_chat_odoo(no_hp, limit=6):
    try:
        uid, models = get_odoo_connection()
        nomor_clean = normalisasi_nomor(no_hp)
        tail = nomor_clean[-9:] if len(nomor_clean) >= 9 else nomor_clean
        fields = kolom_telepon(uid, models)
        lead_ids = models.execute_kw(
            ODOO_DB, uid, ODOO_PASS,
            "crm.lead", "search",
            [domain_telepon(fields, "ilike", tail)],
            {"limit": 1, "order": "id desc"}
        )
        if not lead_ids:
            return ""

        msgs = models.execute_kw(
            ODOO_DB, uid, ODOO_PASS,
            "mail.message", "search_read",
            [[["model", "=", "crm.lead"], ["res_id", "=", lead_ids[0]], ["body", "!=", False]]],
            {"fields": ["body"], "order": "date desc", "limit": limit}
        )
        riwayat = []
        for m in reversed(msgs):
            txt = bersihkan_html_odoo(m["body"])
            if txt.startswith(("[WA Masuk]", "[BOT]", "[ADMIN]")):
                riwayat.append(txt)
        return "\n".join(riwayat)
    except Exception:
        return ""


# ==============================================================================
# 4. GEMINI AI (RINA) & WHATSAPP CLOUD API
# ==============================================================================
def buat_balasan_rina(teks_pesan, konteks_chat=""):
    fallback_msg = (
        "Halo! Terima kasih telah menghubungi Alexandrine Property. Saya Rina. "
        "Tim konsultan kami akan segera memberikan informasi lengkap mengenai kebutuhan properti Bapak/Ibu."
    )
    if not GEMINI_KEY:
        return fallback_msg

    prompt_input = teks_pesan
    if konteks_chat:
        prompt_input = (
            f"Riwayat percakapan sebelumnya:\n{konteks_chat}\n\n"
            f"Pesan terbaru dari calon klien:\n{teks_pesan}"
        )

    for nama_model in ["gemini-2.5-flash", "gemini-1.5-flash"]:
        try:
            ai_model = genai.GenerativeModel(nama_model, system_instruction=SYSTEM_PROMPT)
            res = ai_model.generate_content(prompt_input)
            if res and res.text:
                return res.text.strip()
        except Exception as e:
            print(f"Gemini Error ({nama_model}): {e}")

    return fallback_msg


def kirim_balasan_wa(no_hp, teks_balasan):
    try:
        nomor_tujuan = normalisasi_nomor(no_hp)
        url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
        headers = {
            "Authorization": f"Bearer {WA_TOKEN}",
            "Content-Type": "application/json"
        }
        payload = {
            "messaging_product": "whatsapp",
            "to": nomor_tujuan,
            "type": "text",
            "text": {"body": teks_balasan}
        }
        response = requests.post(url, headers=headers, json=payload, timeout=15)
        print(f"Status kirim WA: {response.status_code}, Respon: {response.text}")
        return response.status_code in (200, 201)
    except Exception as e:
        print(f"Gagal kirim WA: {e}")
        return False


# ==============================================================================
# 5. ENDPOINT WEBHOOK WHATSAPP
# ==============================================================================
@app.route("/", methods=["GET"])
def home():
    return "WhatsApp API & Web Inbox Alexandrine Property Aktif.", 200


@app.route("/webhook", methods=["GET"])
def verifikasi():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Forbidden", 403


@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.json or {}
    try:
        entry = data["entry"][0]["changes"][0]["value"]
        if "messages" in entry:
            msg_obj = entry["messages"][0]
            msg_id = msg_obj.get("id")
            if msg_id in processed_msg_ids:
                return "OK", 200
            processed_msg_ids.add(msg_id)
            if len(processed_msg_ids) > 500:
                processed_msg_ids.clear()

            pengirim = normalisasi_nomor(msg_obj["from"])
            msg_type = msg_obj.get("type")
            if msg_type == "text":
                teks = msg_obj.get("text", {}).get("body", "").strip()
            elif msg_type == "button":
                teks = msg_obj.get("button", {}).get("text", "").strip()
            elif msg_type == "interactive":
                inter = msg_obj.get("interactive", {})
                teks = (
                    inter.get("button_reply", {}).get("title")
                    or inter.get("list_reply", {}).get("title")
                    or "[Pesan Interaktif]"
                )
            else:
                teks = f"[Mengirim media: {msg_type}]"

            nama_profil = entry.get("contacts", [{}])[0].get("profile", {}).get("name", pengirim)

            if pengirim and teks:
                # 1. Simpan pesan masuk calon klien ke Chatter Odoo
                catat_ke_chatter_odoo(pengirim, nama_profil, f"[WA Masuk] {teks}")

                # 2. Jika balasan otomatis sedang dijeda admin untuk nomor ini, jangan balas otomatis
                if bot_paused.get(pengirim, False):
                    return "OK", 200

                # 3. Buat balasan Rina (Gemini) & kirim ke WhatsApp
                konteks = ambil_konteks_chat_odoo(pengirim, limit=6)
                ai_reply = buat_balasan_rina(teks, konteks)

                if kirim_balasan_wa(pengirim, ai_reply):
                    catat_ke_chatter_odoo(pengirim, nama_profil, f"[BOT] {ai_reply}")

    except Exception as e:
        print(f"Error proses webhook: {e}")

    return "OK", 200


# ==============================================================================
# 6. HALAMAN WEB INBOX UNTUK HP (/inbox)
# ==============================================================================
@app.route("/inbox")
def web_inbox():
    if request.args.get("pin") != INBOX_PIN:
        return """
        <!DOCTYPE html>
        <html lang="id">
        <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Login Inbox</title></head>
        <body style="font-family:sans-serif;background:#ece5dd;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
          <div style="background:white;padding:24px;border-radius:12px;width:90%;max-width:340px;box-shadow:0 2px 10px rgba(0,0,0,0.1);text-align:center;">
            <h3 style="margin-top:0;color:#075E54;">Alexandrine Property</h3>
            <p style="font-size:13px;color:#666;">Masukkan PIN Admin untuk membuka WhatsApp Inbox</p>
            <form method="get">
              <input type="password" inputmode="numeric" name="pin" placeholder="PIN Admin" required
                     style="padding:12px;width:100%;box-sizing:border-box;margin-bottom:12px;border-radius:8px;border:1px solid #ccc;font-size:16px;text-align:center;">
              <button type="submit" style="padding:12px;width:100%;background:#075E54;color:white;border:none;border-radius:8px;font-weight:bold;font-size:15px;">Masuk Inbox</button>
            </form>
          </div>
        </body>
        </html>
        """, 401
    return render_template_string(INBOX_HTML, pin=INBOX_PIN)


@app.route("/api/inbox/data")
def api_inbox_data():
    if request.args.get("pin") != INBOX_PIN:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        uid, models = get_odoo_connection(InboxOdooTransport)
        fields = kolom_telepon(uid, models)
        messages = models.execute_kw(
            ODOO_DB, uid, ODOO_PASS, "mail.message", "search_read",
            [[["model", "=", "crm.lead"], "|", "|", ["body", "ilike", "[WA Masuk]"],
              ["body", "ilike", "[BOT]"], ["body", "ilike", "[ADMIN]"]]],
            {"fields": ["res_id", "body", "date"], "order": "date desc, id desc", "limit": 20}
        )
        recent_ids = list({message["res_id"] for message in messages})
        lead_fields = ["id", "name", "contact_name", *fields, "description"]
        leads = models.execute_kw(
            ODOO_DB, uid, ODOO_PASS, "crm.lead", "search_read",
            [[["id", "in", recent_ids]]], {"fields": lead_fields}
        ) if recent_ids else []
        legacy = models.execute_kw(
            ODOO_DB, uid, ODOO_PASS, "crm.lead", "search_read",
            [[["description", "ilike", "Pesan Masuk:"], ["id", "not in", recent_ids]]],
            {"fields": lead_fields, "order": "write_date desc", "limit": 25}
        )
        leads.extend(legacy)

        if not leads:
            return jsonify({"chats": {}, "paused": bot_paused})

        lead_map = {}
        for l in leads:
            raw_phone = l.get("phone") or l.get("mobile") or ""
            clean_num = normalisasi_nomor(raw_phone)
            if clean_num:
                nama_tampil = l.get("contact_name") or l.get("name") or clean_num
                nama_tampil = nama_tampil.replace("WA Properti: ", "")
                lead_map[l["id"]] = {
                    "number": clean_num,
                    "name": nama_tampil,
                    "description": l.get("description") or ""
                }

        chats = {}
        for msg in reversed(messages):
            lid = msg["res_id"]
            if lid not in lead_map:
                continue

            clean_text = bersihkan_html_odoo(msg["body"])
            if not clean_text:
                continue

            if clean_text.startswith("[WA Masuk]"):
                sender = "user"
                display_text = clean_text.replace("[WA Masuk]", "", 1).strip()
            elif clean_text.startswith("[BOT]"):
                sender = "bot"
                display_text = clean_text.replace("[BOT]", "", 1).strip()
            elif clean_text.startswith("[ADMIN]"):
                sender = "admin"
                display_text = clean_text.replace("[ADMIN]", "", 1).strip()
            else:
                continue

            num = lead_map[lid]["number"]
            if num not in chats:
                chats[num] = {"name": lead_map[lid]["name"], "messages": []}

            jam_wib = ""
            if msg.get("date"):
                try:
                    dt_utc = datetime.strptime(msg["date"], "%Y-%m-%d %H:%M:%S")
                    jam_wib = (dt_utc + timedelta(hours=7)).strftime("%d/%m %H:%M")
                except Exception:
                    jam_wib = msg["date"][11:16]

            chats[num]["messages"].append({
                "sender": sender,
                "text": display_text,
                "time": jam_wib
            })

        # Tampilkan juga riwayat lama yang tersimpan di kolom description Odoo jika ada
        for lid, info in lead_map.items():
            num = info["number"]
            if num not in chats and "Pesan Masuk:" in info["description"]:
                parts = info["description"].split("\n\nBalasan AI:", 1)
                msg_in = parts[0].replace("Pesan Masuk:", "").strip()
                msg_ai = parts[1].strip() if len(parts) > 1 else ""
                chats[num] = {"name": info["name"], "messages": [{"sender": "user", "text": msg_in, "time": "Riwayat"}]}
                if msg_ai:
                    chats[num]["messages"].append({"sender": "bot", "text": msg_ai, "time": "Riwayat"})

        return jsonify({"chats": chats, "paused": bot_paused})
    except Exception as e:
        app.logger.exception("Gagal mengambil riwayat Web Inbox dari Odoo")
        return jsonify({"error": "Riwayat percakapan gagal dimuat.", "chats": {}, "paused": {}}), 503


@app.route("/api/inbox/send", methods=["POST"])
def api_inbox_send():
    data = request.json or {}
    if data.get("pin") != INBOX_PIN:
        return jsonify({"error": "Unauthorized"}), 401

    nomor = normalisasi_nomor(data.get("number"))
    pesan = data.get("text", "").strip()
    if not nomor or not pesan:
        return jsonify({"ok": False}), 400

    if kirim_balasan_wa(nomor, pesan):
        catat_ke_chatter_odoo(nomor, nomor, f"[ADMIN] {pesan}")
        bot_paused[nomor] = True  # Otomatis jeda Rina AI saat admin membalas manual
        return jsonify({"ok": True})

    return jsonify({"ok": False, "error": "Gagal mengirim pesan ke WhatsApp"}), 500


@app.route("/api/inbox/toggle-bot", methods=["POST"])
def api_toggle_bot():
    data = request.json or {}
    if data.get("pin") != INBOX_PIN:
        return jsonify({"error": "Unauthorized"}), 401
    nomor = normalisasi_nomor(data.get("number"))
    bot_paused[nomor] = not bot_paused.get(nomor, False)
    return jsonify({"ok": True, "paused": bot_paused[nomor]})


INBOX_HTML = """
<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>WA Alexandrine Property</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { background: #ece5dd; height: 100dvh; display: flex; flex-direction: column; overflow: hidden; }
  .header { background: #075E54; color: white; padding: 14px 16px; display: flex; justify-content: space-between; align-items: center; flex-shrink: 0; }
  .header h2 { font-size: 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 200px; }
  .btn-back { background: none; border: none; color: white; font-size: 20px; margin-right: 10px; cursor: pointer; display: none; }
  .btn-bot { background: #25D366; color: #075E54; border: none; padding: 6px 10px; border-radius: 14px; font-size: 11px; font-weight: bold; cursor: pointer; display: none; flex-shrink: 0; }
  .btn-bot.paused { background: #ffcc00; color: #222; }
  #list-view { flex: 1; overflow-y: auto; background: white; }
  .chat-item { padding: 14px 16px; border-bottom: 1px solid #f0f0f0; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
  .chat-item:active { background: #f2f2f2; }
  .chat-name { font-weight: 600; font-size: 15px; color: #111; }
  .chat-preview { font-size: 13px; color: #666; margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 230px; }
  .badge-pause { display: inline-block; margin-top: 4px; font-size: 10px; background: #fff3cd; color: #856404; padding: 2px 6px; border-radius: 6px; font-weight: 600; }
  #chat-view { display: none; flex: 1; flex-direction: column; overflow: hidden; }
  #messages { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px; }
  .msg { max-width: 82%; padding: 8px 12px; border-radius: 10px; font-size: 14px; line-height: 1.4; word-wrap: break-word; white-space: pre-wrap; box-shadow: 0 1px 1px rgba(0,0,0,0.08); }
  .msg.user { background: white; align-self: flex-start; border-top-left-radius: 0; }
  .msg.bot { background: #e1f5fe; align-self: flex-end; border-top-right-radius: 0; }
  .msg.admin { background: #dcf8c6; align-self: flex-end; border-top-right-radius: 0; }
  .msg-meta { font-size: 10px; color: #666; text-align: right; margin-top: 4px; }
  .input-bar { display: flex; padding: 8px; background: #f0f0f0; gap: 8px; flex-shrink: 0; }
  .input-bar input { flex: 1; padding: 10px 14px; border-radius: 20px; border: 1px solid #ddd; outline: none; font-size: 15px; background: white; }
  .input-bar button { background: #075E54; color: white; border: none; padding: 0 18px; border-radius: 20px; font-weight: bold; cursor: pointer; }
  .empty { text-align: center; color: #777; margin-top: 60px; font-size: 14px; padding: 0 24px; line-height: 1.5; }
</style>
</head>
<body>
  <div class="header">
    <div style="display:flex;align-items:center;overflow:hidden;">
      <button class="btn-back" id="btn-back" onclick="showList()">←</button>
      <h2 id="header-title">Alexandrine Property</h2>
    </div>
    <button class="btn-bot" id="btn-bot" onclick="toggleBot()">Rina AI: AKTIF</button>
  </div>

  <div id="history-status" role="status" hidden style="padding:12px;background:#fff3cd;">
    Riwayat percakapan gagal dimuat. <button type="button" onclick="fetchData()">Coba lagi</button>
  </div>
  <div id="list-view"><div class="empty" id="history-loading">Memuat riwayat percakapan dari Odoo CRM...</div></div>

  <div id="chat-view">
    <div id="messages"></div>
    <form class="input-bar" onsubmit="sendMessage(event)">
      <input type="text" id="msg-input" placeholder="Ketik balasan ke WA..." autocomplete="off">
      <button type="submit" id="btn-send">Kirim</button>
    </form>
  </div>

<script>
  const PIN = "{{ pin }}";
  let currentNumber = null;
  let allData = { chats: {}, paused: {} };

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  let loading = false;
  const historyStatus = document.getElementById("history-status");

  async function fetchData() {
    if (loading) return;
    loading = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 18000);
    try {
      const res = await fetch(`/api/inbox/data?pin=${encodeURIComponent(PIN)}`, {
        signal: controller.signal,
        cache: "no-store"
      });
      if (!res.ok) throw new Error("HTTP " + res.status);
      allData = await res.json();
      renderUI();
      historyStatus.hidden = true;
    } catch (e) {
      const placeholder = document.getElementById("history-loading");
      if (placeholder) placeholder.remove();
      historyStatus.hidden = false;
    } finally {
      clearTimeout(timeout);
      loading = false;
    }
  }

  function renderUI() {
    const numbers = Object.keys(allData.chats);
    const listView = document.getElementById("list-view");
    if (numbers.length === 0) {
      listView.innerHTML = '<div class="empty">Belum ada percakapan tersimpan di Odoo.<br>Chat masuk ke +62 851-5185-0554 akan muncul otomatis di sini.</div>';
    } else {
      listView.innerHTML = numbers.map(num => {
        const c = allData.chats[num];
        const last = c.messages[c.messages.length - 1] || { text: "", time: "", sender: "" };
        const isPaused = allData.paused[num];
        const prefix = last.sender === "admin" ? "Anda: " : last.sender === "bot" ? "Rina: " : "";
        return `
          <div class="chat-item" onclick="openChat('${num}')">
            <div>
              <div class="chat-name">${escapeHtml(c.name)}</div>
              <div class="chat-preview">${prefix}${escapeHtml(last.text)}</div>
            </div>
            <div style="text-align:right;flex-shrink:0;margin-left:8px;">
              <div style="font-size:11px;color:#888;">${escapeHtml(last.time)}</div>
              ${isPaused ? '<span class="badge-pause">Rina Dijeda</span>' : ''}
            </div>
          </div>`;
      }).join("");
    }

    if (currentNumber && allData.chats[currentNumber]) {
      const msgs = allData.chats[currentNumber].messages;
      const box = document.getElementById("messages");
      const atBottom = box.scrollHeight - box.scrollTop <= box.clientHeight + 80;
      box.innerHTML = msgs.map(m => {
        const label = m.sender === "bot" ? "Rina • " : m.sender === "admin" ? "Admin • " : "";
        return `
          <div class="msg ${m.sender}">
            <div>${escapeHtml(m.text)}</div>
            <div class="msg-meta">${label}${escapeHtml(m.time)}</div>
          </div>`;
      }).join("");
      if (atBottom) box.scrollTop = box.scrollHeight;
      updateBotButton();
    }
  }

  function openChat(num) {
    currentNumber = num;
    document.getElementById("list-view").style.display = "none";
    document.getElementById("chat-view").style.display = "flex";
    document.getElementById("btn-back").style.display = "inline-block";
    document.getElementById("btn-bot").style.display = "inline-block";
    document.getElementById("header-title").innerText = allData.chats[num].name;
    renderUI();
    const box = document.getElementById("messages");
    box.scrollTop = box.scrollHeight;
  }

  function showList() {
    currentNumber = null;
    document.getElementById("list-view").style.display = "block";
    document.getElementById("chat-view").style.display = "none";
    document.getElementById("btn-back").style.display = "none";
    document.getElementById("btn-bot").style.display = "none";
    document.getElementById("header-title").innerText = "Alexandrine Property";
  }

  function updateBotButton() {
    const btn = document.getElementById("btn-bot");
    const paused = allData.paused[currentNumber];
    btn.innerText = paused ? "Rina AI: DIJEDA" : "Rina AI: AKTIF";
    btn.className = paused ? "btn-bot paused" : "btn-bot";
  }

  async function toggleBot() {
    if (!currentNumber) return;
    await fetch("/api/inbox/toggle-bot", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pin: PIN, number: currentNumber })
    });
    fetchData();
  }

  async function sendMessage(e) {
    e.preventDefault();
    const input = document.getElementById("msg-input");
    const btn = document.getElementById("btn-send");
    const text = input.value.trim();
    if (!text || !currentNumber) return;
    input.value = "";
    btn.disabled = true;
    try {
      await fetch("/api/inbox/send", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin: PIN, number: currentNumber, text: text })
      });
      await fetchData();
    } finally {
      btn.disabled = false;
      input.focus();
    }
  }

  fetchData();
  setInterval(fetchData, 6000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
