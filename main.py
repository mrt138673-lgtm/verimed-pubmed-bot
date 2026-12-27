
import os
import logging
import html
import time
import requests
import xml.etree.ElementTree as ET

from flask import Flask, request, jsonify

# -----------------------------
# Configuration
# -----------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

PUBMED_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

PAGE_SIZE = 5
MAX_ABSTRACT_LENGTH = 1600

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

logger = logging.getLogger("VERIMED")

app = Flask(__name__)

# Temporary search state for each Telegram chat.
# This is intentionally in-memory for the simple first version.
CHAT_SEARCHES = {}

last_webhook_attempt = 0


# -----------------------------
# Telegram API
# -----------------------------

def telegram_api(method, payload=None):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"

    response = requests.post(
        url,
        json=payload or {},
        timeout=25
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram API request failed")

    return result.get("result")


def send_message(chat_id, text, keyboard=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }

    if keyboard:
        payload["reply_markup"] = keyboard

    return telegram_api("sendMessage", payload)


def delete_message(chat_id, message_id):
    try:
        telegram_api("deleteMessage", {
            "chat_id": chat_id,
            "message_id": message_id
        })
    except Exception:
        logger.warning("Could not delete temporary message")


def answer_callback(callback_id):
    try:
        telegram_api("answerCallbackQuery", {
            "callback_query_id": callback_id
        })
    except Exception:
        logger.warning("Callback answer failed")


# -----------------------------
# PubMed API
# -----------------------------

def search_pubmed(term, offset=0):
    """
    Search PubMed using ESearch,
    then fetch article records using EFetch.
    """

    search_response = requests.get(
        f"{PUBMED_URL}/esearch.fcgi",
        params={
            "db": "pubmed",
            "term": term,
            "retmode": "json",
            "retstart": offset,
            "retmax": PAGE_SIZE,
            "sort": "relevance"
        },
        timeout=25
    )

    search_response.raise_for_status()

    search_data = search_response.json()
    result = search_data.get("esearchresult", {})

    ids = result.get("idlist", [])
    total = int(result.get("count", 0))

    if not ids:
        return total, []

    fetch_response = requests.get(
        f"{PUBMED_URL}/efetch.fcgi",
        params={
            "db": "pubmed",
            "id": ",".join(ids),
            "retmode": "xml"
        },
        timeout=25
    )

    fetch_response.raise_for_status()

    root = ET.fromstring(fetch_response.content)

    articles = []

    for article in root.findall(".//PubmedArticle"):

        title_node = article.find(
            ".//ArticleTitle"
        )

        title = (
            "".join(title_node.itertext()).strip()
            if title_node is not None
            else "Title unavailable"
        )

        authors = []

        for author in article.findall(
            ".//AuthorList/Author"
        )[:6]:

            collective = author.findtext("CollectiveName")

            if collective:
                authors.append(collective)
                continue

            last = author.findtext("LastName", "")
            first = author.findtext("ForeName", "")

            name = f"{first} {last}".strip()

            if name:
                authors.append(name)

        pub_date = article.find(".//PubDate")

        date = "Unknown"

        if pub_date is not None:
            date = (
                pub_date.findtext("Year")
                or pub_date.findtext("MedlineDate")
                or pub_date.findtext("MedlineDate")
                or "Unknown"
            )

        journal = (
            article.findtext(".//Journal/Title")
            or "Unknown journal"
        )

        abstract_parts = []

        for part in article.findall(
            ".//Abstract/AbstractText"
        ):
            label = part.attrib.get("Label", "")
            content = "".join(part.itertext()).strip()

            if content:
                if label:
                    abstract_parts.append(
                        f"{label}: {content}"
                    )
                else:
                    abstract_parts.append(content)

        abstract = "\n".join(abstract_parts)

        pmid = (
            article.findtext(".//PMID")
            or ""
        )

        if not pmid:
            continue

        articles.append({
            "pmid": pmid,
            "title": title,
            "authors": authors,
            "date": date,
            "journal": journal,
            "abstract": abstract
        })

    return total, articles


# -----------------------------
# Article formatting
# -----------------------------

def format_article(article, position):

    title = html.escape(article["title"][:500])

    authors = html.escape(
        ", ".join(article["authors"])
        if article["authors"]
        else "Authors unavailable"
    )

    journal = html.escape(article["journal"][:250])

    date = html.escape(article["date"][:100])

    abstract = article["abstract"]

    if abstract:
        if len(abstract) > MAX_ABSTRACT_LENGTH:
            abstract = (
                abstract[:MAX_ABSTRACT_LENGTH]
                + "..."
            )
    else:
        abstract = "No abstract available."

    abstract = html.escape(abstract)

    pmid = article["pmid"]

    url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"

    return (
        f"📄 <b>Article {position}</b>\n\n"
        f"<b>{title}</b>\n\n"
        f"👥 <b>Authors:</b> {authors}\n"
        f"📅 <b>Publication:</b> {date}\n"
        f"📚 <b>Journal:</b> {journal}\n\n"
        f"<b>Abstract:</b>\n{abstract}\n\n"
        f"🔗 <a href=\"{url}\">Read full article on PubMed</a>\n"
        f"<code>PMID: {pmid}</code>"
    )


# -----------------------------
# Search result pagination
# -----------------------------

def make_keyboard(offset, total):

    buttons = []

    if offset > 0:
        buttons.append({
            "text": "⬅️ Previous",
            "callback_data": "page:prev"
        })

    if offset + PAGE_SIZE < total:
        buttons.append({
            "text": "Next ➡️",
            "callback_data": "page:next"
        })

    if not buttons:
        return None

    return {
        "inline_keyboard": [buttons]
    }


def show_results(chat_id, term, offset=0):

    status = send_message(
        chat_id,
        "🔎 Searching PubMed...\nPlease wait."
    )

    try:
        total, articles = search_pubmed(term, offset)

        delete_message(
            chat_id,
            status["message_id"]
        )

        if not articles:
            send_message(
                chat_id,
                "No articles found.\n"
                "Try another English keyword."
            )
            return

        CHAT_SEARCHES[chat_id] = {
            "term": term,
            "offset": offset
        }

        start = offset + 1
        end = offset + len(articles)

        send_message(
            chat_id,
            (
                f"🔬 <b>PubMed Search Results</b>\n"
                f"Query: <code>{html.escape(term)}</code>\n"
                f"Showing {start}-{end} of {total} results."
            ),
            make_keyboard(offset, total)
        )

        for index, article in enumerate(
            articles,
            start=start
        ):
            send_message(
                chat_id,
                format_article(article, index)
            )

        logger.info(
            "Search completed: %s",
            term
        )

    except requests.RequestException:
        delete_message(chat_id, status["message_id"])

        send_message(
            chat_id,
            "⚠️ PubMed is temporarily unavailable.\n"
            "Please try again later."
        )

        logger.exception("PubMed request failed")

    except Exception:
        delete_message(chat_id, status["message_id"])

        send_message(
            chat_id,
            "⚠️ An error occurred.\n"
            "Please try again."
        )

        logger.exception("Search processing failed")


# -----------------------------
# Telegram message handling
# -----------------------------

def handle_message(message):

    chat = message.get("chat", {})
    chat_id = chat.get("id")

    text = (message.get("text") or "").strip()

    if not chat_id or not text:
        return

    if text.startswith("/start"):
        send_message(
            chat_id,
            (
                "👋 <b>Welcome to VERIMED Research Bot</b>\n\n"
                "Search scientific articles from PubMed.\n\n"
                "Send an English scientific keyword.\n\n"
                "<b>Example:</b>\n"
                "<code>Vitamin D</code>\n"
                "<code>Neuroinflammation</code>\n"
                "<code>Omega-3 fatty acids</code>\n\n"
                "Use /help for instructions."
            )
        )
        return

    if text.startswith("/help"):
        send_message(
            chat_id,
            (
                "<b>How to use VERIMED</b>\n\n"
                "1. Send an English scientific keyword.\n"
                "2. Wait for PubMed results.\n"
                "3. Read the article title and abstract.\n"
                "4. Open the PubMed link for full details.\n\n"
                "You can use the Next and Previous buttons."
            )
        )
        return

    if text.startswith("/cancel"):
        CHAT_SEARCHES.pop(chat_id, None)

        send_message(
            chat_id,
            "Search cancelled. Send a new keyword."
        )
        return

    if text.startswith("/"):
        send_message(
            chat_id,
            "Unknown command. Use /help."
        )
        return

    if len(text) > 200:
        send_message(
            chat_id,
            "Please keep your search query under 200 characters."
        )
        return

    show_results(chat_id, text, 0)


# -----------------------------
# Callback handling
# -----------------------------

def handle_callback(callback):

    callback_id = callback.get("id")
    data = callback.get("data", "")

    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")

    answer_callback(callback_id)

    if not chat_id:
        return

    state = CHAT_SEARCHES.get(chat_id)

    if not state:
        send_message(
            chat_id,
            "Search session expired. Please search again."
        )
        return

    term = state["term"]
    offset = state["offset"]

    if data == "page:next":
        offset += PAGE_SIZE

    elif data == "page:prev":
        offset = max(0, offset - PAGE_SIZE)

    else:
        return

    show_results(chat_id, term, offset)


# -----------------------------
# Webhook registration
# -----------------------------

def configure_webhook():

    global last_webhook_attempt

    if not BOT_TOKEN or not WEBHOOK_SECRET or not RENDER_URL:
        logger.warning(
            "Webhook setup skipped: missing environment variables"
        )
        return False

    if time.time() - last_webhook_attempt < 60:
        return False

    last_webhook_attempt = time.time()

    try:
        telegram_api("setWebhook", {
            "url": f"{RENDER_URL}/telegram/webhook",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": [
                "message",
                "callback_query"
            ],
            "drop_pending_updates": False
        })

        logger.info("Telegram webhook configured")
        return True

    except Exception:
        logger.exception("Webhook configuration failed")
        return False


# Try registering the webhook when the application starts.
configure_webhook()


# -----------------------------
# HTTP routes
# -----------------------------

@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "name": "VERIMED Research Bot",
        "status": "running",
        "database": "PubMed"
    })


@app.route("/health", methods=["GET"])
def health():

    if not BOT_TOKEN or not WEBHOOK_SECRET:
        return jsonify({
            "status": "missing_configuration"
        }), 503

    if not RENDER_URL:
        return jsonify({
            "status": "missing_render_url"
        }), 503

    configure_webhook()

    return jsonify({
        "status": "ok"
    })


@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():

    received_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        ""
    )

    if (
        not WEBHOOK_SECRET
        or received_secret != WEBHOOK_SECRET
    ):
        return jsonify({
            "error": "Unauthorized"
        }), 403

    update = request.get_json(silent=True) or {}

    try:
        if "message" in update:
            handle_message(update["message"])

        elif "callback_query" in update:
            handle_callback(update["callback_query"])

    except Exception:
        logger.exception("Update handling failed")

        return jsonify({
            "error": "Processing failed"
        }), 500

    return jsonify({
        "ok": True
    }), 200


if __name__ == "__main__":

    port = int(os.getenv("PORT", "10000"))

    app.run(
        host="0.0.0.0",
        port=port
    )
    
