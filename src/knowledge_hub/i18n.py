"""Bot messages in Spanish and English, and a light-weight language detector."""

from __future__ import annotations

import html
import re

_ES = set(
    """
    el la los las de del que qué y en un una por para con sobre cómo como cuál cuáles qué he has
    guardado guardados artículos artículo encuentra busca resume resumen dime tengo mis es son está
    alternativas basándome basándote según opciones existen hay
    """.split()
)
_EN = set(
    """
    the of and to in is are what which how have has i my me saved about find show summarize articles
    article bookmarked based on options exist there alternatives
    """.split()
)


def detect_language(text: str, hint: str | None = None) -> str:
    """Return 'es' or 'en'. Uses the words of the text, then the Telegram language hint."""
    words = re.findall(r"[a-záéíóúñü]+", (text or "").lower())
    es = sum(w in _ES for w in words) + 2 * bool(re.search(r"[¿¡ñ]|ción\b", text or ""))
    en = sum(w in _EN for w in words)
    if es > en:
        return "es"
    if en > es:
        return "en"
    return "es" if (hint or "").lower().startswith("es") else "en"


MESSAGES: dict[str, dict[str, str]] = {
    "start": {
        "en": "👋 <b>Personal Knowledge Hub</b>\n\nSend me a link and I will read, summarise and index it.\n"
        "Ask me a question and I will answer from what you have saved.\n\n/help shows all commands.",
        "es": "👋 <b>Personal Knowledge Hub</b>\n\nEnvíame un enlace y lo leeré, resumiré e indexaré.\n"
        "Hazme una pregunta y responderé con lo que tienes guardado.\n\n/help muestra todos los comandos.",
    },
    "help": {
        "en": "<b>How to use</b>\n• Send a URL (add text to keep it as a note; #hashtags become tags).\n"
        "• Send a question in plain language.\n\n<b>Commands</b>\n/search &lt;query&gt; — search without AI\n"
        "/recent — last saved documents\n/stats — statistics\n/delete &lt;id&gt; — delete a document\n"
        "/retry &lt;id&gt; — retry a failed document\n/backup — back up to S3 now\n/help — this help",
        "es": "<b>Cómo usarlo</b>\n• Envía una URL (el texto que añadas se guarda como nota; los #hashtags son etiquetas).\n"
        "• Envía una pregunta en lenguaje natural.\n\n<b>Comandos</b>\n/search &lt;texto&gt; — buscar sin IA\n"
        "/recent — últimos documentos guardados\n/stats — estadísticas\n/delete &lt;id&gt; — borrar un documento\n"
        "/retry &lt;id&gt; — reintentar un documento fallido\n/backup — hacer backup en S3 ahora\n/help — esta ayuda",
    },
    "queued": {"en": "📥 Received — queued for processing (#{id})", "es": "📥 Recibido — en cola (#{id})"},
    "processing": {"en": "⚙️ Processing #{id}… (attempt {attempt})", "es": "⚙️ Procesando #{id}… (intento {attempt})"},
    "exists": {"en": "📚 Already saved as #{id}: {title}", "es": "📚 Ya estaba guardado como #{id}: {title}"},
    "in_progress": {"en": "⏳ #{id} is already being processed.", "es": "⏳ #{id} ya se está procesando."},
    "requeued": {"en": "🔁 #{id} had failed — queued again.", "es": "🔁 #{id} había fallado — vuelve a la cola."},
    "indexed": {"en": "✅ Saved #{id}", "es": "✅ Guardado #{id}"},
    "saved_no_summary": {
        "en": "✅ Saved #{id}, but without a summary: I could not read the page ({reason}).",
        "es": "✅ Guardado #{id}, pero sin resumen: no pude leer la página ({reason}).",
    },
    "duplicate": {
        "en": "📚 Same document as #{orig} ({title}) — not saved twice.",
        "es": "📚 Es el mismo documento que #{orig} ({title}) — no se guarda dos veces.",
    },
    "retrying": {
        "en": "⚠️ #{id} failed: {error}\nI will retry automatically.",
        "es": "⚠️ #{id} falló: {error}\nLo reintentaré automáticamente.",
    },
    "failed": {
        "en": "❌ #{id} failed: {error}\nUse /retry {id} to try again.",
        "es": "❌ #{id} falló: {error}\nUsa /retry {id} para intentarlo de nuevo.",
    },
    "invalid_url": {"en": "🚫 Not accepted: {url}\n{reason}", "es": "🚫 No aceptada: {url}\n{reason}"},
    "too_many_urls": {
        "en": "Only the first {n} links were processed.",
        "es": "Solo se han procesado los {n} primeros enlaces.",
    },
    "not_found_kb": {
        "en": "🤷 I found nothing relevant in your knowledge base about that.",
        "es": "🤷 No he encontrado nada relevante en tu base de conocimiento sobre eso.",
    },
    "thinking": {"en": "🔎 Searching your knowledge base…", "es": "🔎 Buscando en tu base de conocimiento…"},
    "sources": {"en": "Sources", "es": "Fuentes"},
    "error": {
        "en": "Something went wrong. Please try again later.",
        "es": "Algo ha fallado. Inténtalo de nuevo más tarde.",
    },
    "llm_error": {
        "en": "The AI provider is not available right now ({reason}). Try again later.",
        "es": "El proveedor de IA no está disponible ahora ({reason}). Inténtalo más tarde.",
    },
    "usage_search": {"en": "Usage: /search &lt;query&gt;", "es": "Uso: /search &lt;texto&gt;"},
    "usage_id": {"en": "Usage: /{cmd} &lt;document id&gt;", "es": "Uso: /{cmd} &lt;id del documento&gt;"},
    "no_results": {"en": "No results.", "es": "Sin resultados."},
    "no_documents": {"en": "No documents yet. Send me a link!", "es": "Aún no hay documentos. ¡Envíame un enlace!"},
    "doc_not_found": {"en": "Document #{id} not found.", "es": "No existe el documento #{id}."},
    "confirm_delete": {"en": "Delete #{id}: {title}?", "es": "¿Borrar #{id}: {title}?"},
    "deleted": {"en": "🗑 Deleted #{id}.", "es": "🗑 Borrado #{id}."},
    "cancelled": {"en": "Cancelled.", "es": "Cancelado."},
    "yes_delete": {"en": "Yes, delete", "es": "Sí, borrar"},
    "cancel": {"en": "Cancel", "es": "Cancelar"},
    "retry_queued": {"en": "🔁 #{id} queued again.", "es": "🔁 #{id} en cola de nuevo."},
    "retry_ready": {"en": "#{id} is already indexed.", "es": "#{id} ya está indexado."},
    "retry_in_progress": {
        "en": "#{id} is already queued or processing.",
        "es": "#{id} ya está en cola o procesándose.",
    },
    "retry_duplicate": {
        "en": "#{id} is a duplicate of another document.",
        "es": "#{id} es un duplicado de otro documento.",
    },
    "recent_title": {"en": "<b>Recently saved</b>", "es": "<b>Guardado recientemente</b>"},
    "unknown_command": {"en": "Unknown command. See /help.", "es": "Comando desconocido. Mira /help."},
    "backup_running": {"en": "💾 Backing up to S3…", "es": "💾 Haciendo backup en S3…"},
    "backup_done": {
        "en": "✅ Backup uploaded: {documents} documents, dump {dump}, export {export}.\n{location}",
        "es": "✅ Backup subido: {documents} documentos, dump {dump}, export {export}.\n{location}",
    },
    "backup_failed": {"en": "❌ Backup failed: {error}", "es": "❌ El backup falló: {error}"},
    "backup_disabled": {
        "en": "Backups are not configured (set S3_BUCKET).",
        "es": "Los backups no están configurados (falta S3_BUCKET).",
    },
}


def t(key: str, lang: str, **kwargs: object) -> str:
    """Render a message for Telegram HTML parse mode. Every substituted value is HTML-escaped."""
    entry = MESSAGES[key]
    template = entry.get(lang) or entry["en"]
    if not kwargs:
        return template
    return template.format(**{k: html.escape(str(v), quote=False) for k, v in kwargs.items()})
