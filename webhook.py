import hmac
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import requests
from flask import Flask, jsonify, request

from bot import (
    MENU_BODY,
    MENU_BUTTONS,
    MENU_FOOTER,
    MENU_HEADER,
    MENU_MESSAGE,
    build_reply,
    is_menu_request,
)
from config import env, required_env
from whatsapp import normalize_chat_id, send_green_api, send_green_api_interactive


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

_executor = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="green-webhook",
)

# A GREEN-API reenvia notificações não confirmadas a cada minuto por até 24 h
# (skill green-api-webhooks). A janela de deduplicação cobre esse prazo com folga,
# para um reenvio tardio não gerar uma segunda resposta ao cliente.
_RECENT_MESSAGE_TTL_SECONDS = 26 * 3600
_MAX_RECENT_MESSAGE_IDS = 5000

# Estados da instância em que o bot não consegue receber nem enviar mensagens.
_INSTANCE_DOWN_STATES = {"notAuthorized", "blocked", "sleepMode", "suspended", "yellowCard"}
_recent_message_ids: dict[str, float] = {}
_recent_message_lock = Lock()


def authorized_chat_id() -> str:
    return required_env("AUTHORIZED_CHAT_ID")


def _same_chat(a: str, b: str) -> bool:
    try:
        return bool(a and b) and normalize_chat_id(a) == normalize_chat_id(b)
    except ValueError:
        return False


def authorized_chat_ids() -> list[str]:
    """Chat principal (Tadeu) e, opcionalmente, AUTHORIZED_CHAT_ID_2 (Rangel)."""
    ids = [authorized_chat_id()]
    second = env("AUTHORIZED_CHAT_ID_2")
    if second:
        ids.append(second)
    return ids


def is_authorized_chat(incoming_chat_id: str) -> bool:
    return any(_same_chat(incoming_chat_id, allowed) for allowed in authorized_chat_ids())


def reply_chat_id(incoming_chat_id: str) -> str:
    # GREEN_API_REPLY_CHAT_ID vale só para o chat principal; os demais
    # recebem a resposta no próprio chat de onde a mensagem veio.
    if _same_chat(incoming_chat_id, authorized_chat_id()):
        return env("GREEN_API_REPLY_CHAT_ID") or incoming_chat_id
    return incoming_chat_id


def authorized_instance_id() -> str:
    return required_env("GREEN_API_ID")


def _expected_authorization_header() -> str:
    token = required_env("GREEN_API_WEBHOOK_TOKEN")
    lowered = token.lower()

    if lowered.startswith("bearer ") or lowered.startswith("basic "):
        return token

    return f"Bearer {token}"


def webhook_authorized(authorization_header: str) -> bool:
    expected = _expected_authorization_header()
    actual = str(authorization_header or "").strip()
    if not actual:
        return False
    # Compara em bytes: hmac.compare_digest recusa textos com caracteres não ASCII,
    # e um cabeçalho assim não pode virar erro 500 (que faria a GREEN-API reenviar).
    return hmac.compare_digest(
        actual.encode("utf-8", "surrogateescape"),
        expected.encode("utf-8", "surrogateescape"),
    )


def log_instance_state(payload: dict) -> None:
    """Registra quando o número do bot desconecta ou volta, para não falhar em silêncio."""
    state = str(payload.get("stateInstance") or "").strip()
    if state in _INSTANCE_DOWN_STATES:
        logger.warning(
            "Instância GREEN-API mudou para '%s': o bot não recebe nem envia "
            "mensagens até o WhatsApp ser reconectado.",
            state,
        )
    elif state:
        logger.info("Instância GREEN-API mudou para '%s'.", state)


def _green_api_settings() -> tuple[str, str, str]:
    return (
        env("GREEN_API_URL", "https://api.green-api.com"),
        required_env("GREEN_API_ID"),
        required_env("GREEN_API_TOKEN"),
    )


# ---------------------------------------------------------------------------
# Repasse de promoções para o bot de promoções
#
# A instância GREEN-API é a mesma dos dois bots e o webhook aponta para cá.
# Mensagens de promoção (link no texto/legenda ou imagem) e comandos do bot de
# promoções ("/quero", 👍/👎 nos avisos do caçador) enviados pelos números
# de PROMO_FORWARD_CHAT_IDS são repassadas, com o corpo original intacto, para
# PROMO_WEBHOOK_URL (segredo: contém o ADMIN_SECRET do bot de promoções) e NÃO
# são processadas pelo bot solar. Sem PROMO_WEBHOOK_URL nada é repassado.
# ---------------------------------------------------------------------------
# o dono no formato @lid (como a GREEN-API entrega as mensagens dele) e no formato @c.us
_PROMO_DEFAULT_CHAT_IDS = "10257136906457@lid,557788328324@c.us"
_PROMO_FORWARD_TIMEOUT_SECONDS = 5
_PROMO_LINK = re.compile(r"https?://", re.IGNORECASE)


def promo_webhook_url() -> str:
    return env("PROMO_WEBHOOK_URL")


def promo_forward_chat_ids() -> list[str]:
    raw = env("PROMO_FORWARD_CHAT_IDS", _PROMO_DEFAULT_CHAT_IDS)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _phone_key(chat_id: str) -> str:
    """Telefone do chatId, sem o 9 extra de celular brasileiro (55 DD 9 XXXX-XXXX)."""
    value = str(chat_id or "").strip()
    if "@" in value and not value.endswith("@c.us"):
        return value  # @lid, @g.us: compara exato
    digits = "".join(ch for ch in value.split("@")[0] if ch.isdigit())
    if digits.startswith("55") and len(digits) == 13 and digits[4] == "9":
        digits = digits[:4] + digits[5:]
    return digits


def is_promo_sender(sender_data: dict) -> bool:
    allowed = {_phone_key(item) for item in promo_forward_chat_ids()}
    allowed.discard("")
    for field in ("chatId", "sender"):
        key = _phone_key(str(sender_data.get(field) or ""))
        if key and key in allowed:
            return True
    return False


def is_promo_message(message_data: dict) -> bool:
    if str(message_data.get("typeMessage") or "").strip() == "imageMessage":
        return True
    texts = [
        (message_data.get("textMessageData") or {}).get("textMessage"),
        (message_data.get("extendedTextMessageData") or {}).get("text"),
        (message_data.get("fileMessageData") or {}).get("caption"),
    ]
    return any(_PROMO_LINK.search(str(text or "")) for text in texts)


# Comandos e respostas que são do bot de promoções (o bot solar não usa "/"):
# "/quero tv 32", "/pedidos", "/cacador"... e 👍/👎 nos avisos do caçador de preços.
_PROMO_FEEDBACK = re.compile(r"^\s*(?:👍|👎)")
_PROMO_ALERT_MARKERS = ("Caçador de preços", "(aviso C")


def _message_texts(message_data: dict) -> list[str]:
    return [
        str(text or "")
        for text in (
            (message_data.get("textMessageData") or {}).get("textMessage"),
            (message_data.get("extendedTextMessageData") or {}).get("text"),
        )
        if text
    ]


def is_promo_command(message_data: dict) -> bool:
    texts = _message_texts(message_data)
    if any(text.lstrip().startswith("/") for text in texts):
        return True
    if any(_PROMO_FEEDBACK.match(text) for text in texts):
        return True
    quoted = message_data.get("quotedMessage") or {}
    quoted_text = " ".join(
        str(quoted.get(field) or "") for field in ("textMessage", "caption", "text")
    )
    return any(marker in quoted_text for marker in _PROMO_ALERT_MARKERS)


# Grupos de WhatsApp que servem de fonte de promoções, pelo nome do grupo
# (sem diferenciar maiúsculas e acentos). Só mensagens com link ou imagem são repassadas.
_PROMO_SOURCE_GROUPS_DEFAULT = "xet das promo"


def _fold(text: str) -> str:
    import unicodedata

    value = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return " ".join(value.lower().split())


def promo_source_groups() -> list[str]:
    raw = env("PROMO_SOURCE_GROUPS", _PROMO_SOURCE_GROUPS_DEFAULT)
    return [_fold(item) for item in raw.split(",") if _fold(item)]


def is_promo_source_group(sender_data: dict) -> bool:
    if not str(sender_data.get("chatId") or "").endswith("@g.us"):
        return False
    name = _fold(sender_data.get("chatName") or "")
    return bool(name) and any(key in name for key in promo_source_groups())


def should_forward_promo(payload: dict) -> bool:
    if not isinstance(payload, dict) or payload.get("typeWebhook") != "incomingMessageReceived":
        return False
    if not promo_webhook_url():
        return False
    sender_data = payload.get("senderData")
    message_data = payload.get("messageData")
    if not isinstance(sender_data, dict) or not isinstance(message_data, dict):
        return False
    # canais do WhatsApp que o número segue (ex.: Promoções do Pelando) são só fonte de promoções
    if str(sender_data.get("chatId") or "").endswith("@newsletter"):
        return True
    # grupos de promoções que o número participa (ex.: Xet das Promoções) também são fonte
    if is_promo_source_group(sender_data) and is_promo_message(message_data):
        return True
    return is_promo_sender(sender_data) and (
        is_promo_message(message_data) or is_promo_command(message_data)
    )


def forward_promo(raw_body: bytes, message_id: str = "") -> None:
    """Envia o corpo original ao bot de promoções. Nunca levanta exceção."""
    try:
        response = requests.post(
            promo_webhook_url(),
            data=raw_body,
            headers={"Content-Type": "application/json"},
            timeout=_PROMO_FORWARD_TIMEOUT_SECONDS,
        )
        if response.ok:
            logger.info("Promoção repassada ao bot de promoções: %s", message_id or "sem id")
        else:
            logger.warning("Bot de promoções recusou o repasse (HTTP %s).", response.status_code)
    except Exception as exc:  # o repasse nunca pode derrubar o bot solar
        # não registra a URL: ela contém o segredo do bot de promoções
        logger.warning("Falha ao repassar promoção: %s", type(exc).__name__)


def _extract_text(message_data: dict) -> str:
    message_type = str(message_data.get("typeMessage") or "").strip()

    if message_type == "textMessage":
        data = message_data.get("textMessageData")
        if isinstance(data, dict):
            return str(data.get("textMessage") or "").strip()

    if message_type == "extendedTextMessage":
        data = message_data.get("extendedTextMessageData")
        if isinstance(data, dict):
            return str(data.get("text") or "").strip()

    return ""


def _extract_button_selection(message_data: dict) -> str:
    message_type = str(message_data.get("typeMessage") or "").strip()

    if message_type in {
        "templateButtonsReplyMessage",
        "templateButtonReplyMessage",
    }:
        data = (
            message_data.get("templateButtonReplyMessage")
            or message_data.get("templateButtonsReplyMessage")
            or {}
        )
        if isinstance(data, dict):
            return str(
                data.get("selectedId")
                or data.get("selectedButtonId")
                or data.get("selectedDisplayText")
                or ""
            ).strip()

    if message_type == "buttonsResponseMessage":
        data = message_data.get("buttonsResponseMessage")
        if isinstance(data, dict):
            return str(
                data.get("selectedButtonId")
                or data.get("selectedButtonText")
                or ""
            ).strip()

    if message_type == "interactiveButtonsResponse":
        data = message_data.get("interactiveButtonsResponse")
        if isinstance(data, dict):
            return str(
                data.get("selectedId")
                or data.get("selectedButtonId")
                or data.get("buttonId")
                or data.get("selectedDisplayText")
                or ""
            ).strip()

    if message_type in {
        "interactiveButtonsReply",
        "interactiveButtonReply",
    }:
        data = (
            message_data.get("interactiveButtonsReply")
            or message_data.get("interactiveButtonReply")
            or {}
        )
        if isinstance(data, dict):
            return str(
                data.get("selectedId")
                or data.get("selectedButtonId")
                or data.get("buttonId")
                or data.get("selectedDisplayText")
                or ""
            ).strip()

    return ""


def extract_incoming_message(
    payload: dict,
) -> tuple[str, str, str] | None:
    if not isinstance(payload, dict):
        return None

    if payload.get("typeWebhook") != "incomingMessageReceived":
        return None

    sender_data = payload.get("senderData")
    message_data = payload.get("messageData")

    if not isinstance(sender_data, dict) or not isinstance(message_data, dict):
        return None

    chat_id = str(sender_data.get("chatId") or "").strip()
    if not chat_id:
        return None

    body = _extract_text(message_data) or _extract_button_selection(message_data)
    if not body:
        return None

    message_id = str(payload.get("idMessage") or "").strip()
    return message_id, chat_id, body


def _is_duplicate_message(message_id: str) -> bool:
    if not message_id:
        return False

    now = time.monotonic()

    with _recent_message_lock:
        expired_before = now - _RECENT_MESSAGE_TTL_SECONDS

        expired_ids = [
            stored_id
            for stored_id, stored_at in _recent_message_ids.items()
            if stored_at < expired_before
        ]
        for stored_id in expired_ids:
            _recent_message_ids.pop(stored_id, None)

        if message_id in _recent_message_ids:
            return True

        _recent_message_ids[message_id] = now

        if len(_recent_message_ids) > _MAX_RECENT_MESSAGE_IDS:
            oldest_id = min(
                _recent_message_ids,
                key=_recent_message_ids.get,
            )
            _recent_message_ids.pop(oldest_id, None)

    return False


def _send_text(chat_id: str, message: str) -> None:
    api_url, id_instance, api_token = _green_api_settings()
    send_green_api(
        api_url=api_url,
        id_instance=id_instance,
        api_token=api_token,
        chat_id=chat_id,
        message=message,
    )


def _send_menu(chat_id: str) -> None:
    api_url, id_instance, api_token = _green_api_settings()

    try:
        send_green_api_interactive(
            api_url=api_url,
            id_instance=id_instance,
            api_token=api_token,
            chat_id=chat_id,
            header=MENU_HEADER,
            body=MENU_BODY,
            footer=MENU_FOOTER,
            buttons=MENU_BUTTONS,
        )
        logger.info("Menu interativo enviado pela GREEN-API.")
    except (RuntimeError, ValueError):
        logger.exception(
            "Falha no menu interativo; tentando fallback textual."
        )
        send_green_api(
            api_url=api_url,
            id_instance=id_instance,
            api_token=api_token,
            chat_id=chat_id,
            message=MENU_MESSAGE,
        )
        logger.info("Menu textual de fallback enviado pela GREEN-API.")


def process_message(chat_id: str, body: str) -> None:
    try:
        if not is_authorized_chat(chat_id):
            logger.info("Mensagem ignorada de chat não autorizado: %s", chat_id)
            return

        target_chat_id = reply_chat_id(chat_id)

        if is_menu_request(body):
            _send_menu(target_chat_id)
            return

        _send_text(target_chat_id, build_reply(body, chat_id=chat_id))
        logger.info("Resposta do bot enviada pela GREEN-API.")
    except Exception:
        logger.exception("Falha ao processar mensagem recebida da GREEN-API.")


@app.get("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.post("/webhook/green-api")
def green_api_webhook():
    try:
        if not webhook_authorized(request.headers.get("Authorization", "")):
            logger.warning("Webhook recusado por falha de autenticação.")
            return "", 401
    except RuntimeError:
        logger.exception("GREEN_API_WEBHOOK_TOKEN não está configurado.")
        return "", 503

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return "", 400

    if payload.get("typeWebhook") == "stateInstanceChanged":
        log_instance_state(payload)
        return "", 200

    if payload.get("typeWebhook") != "incomingMessageReceived":
        return "", 200

    instance_data = payload.get("instanceData")
    if not isinstance(instance_data, dict):
        return "", 400

    try:
        instance_id = str(instance_data.get("idInstance") or "").strip()
        if instance_id != authorized_instance_id():
            logger.warning("Webhook ignorado por ID de instância divergente.")
            return "", 403
    except RuntimeError:
        logger.exception("GREEN_API_ID não está configurado.")
        return "", 503

    # Promoção do dono: vai para o bot de promoções e não é respondida aqui.
    if should_forward_promo(payload):
        message_id = str(payload.get("idMessage") or "").strip()
        if _is_duplicate_message(message_id):
            logger.info("Repasse duplicado ignorado: %s", message_id)
        else:
            _executor.submit(forward_promo, request.get_data(), message_id)
        return "", 200

    incoming = extract_incoming_message(payload)
    if incoming is None:
        message_data = payload.get("messageData")
        message_type = (
            str(message_data.get("typeMessage") or "").strip()
            if isinstance(message_data, dict)
            else ""
        )
        logger.info(
            "Webhook recebido sem conteúdo acionável: typeMessage=%s",
            message_type or "desconhecido",
        )
        return "", 200

    message_id, chat_id, body = incoming

    if _is_duplicate_message(message_id):
        logger.info("Webhook duplicado ignorado: %s", message_id)
        return "", 200

    _executor.submit(process_message, chat_id, body)
    return "", 200
