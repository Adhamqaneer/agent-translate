"""Text and voice DM translation for Instagram API with Unified Login."""

import hashlib
import hmac
import logging
import os
import re
from collections import OrderedDict
from time import monotonic

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .retry_http import post_with_retry, response_error
from .stt import MAX_AUDIO_BYTES, MIME_TYPES, transcribe_audio
from .translator import translate_message


router = APIRouter()
logger = logging.getLogger("uvicorn.error.instagram")

ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN", "").strip()
ACCOUNT_ID = os.getenv("IG_ACCOUNT_ID", "").strip()
VERIFY_TOKEN = os.getenv("IG_VERIFY_TOKEN", "").strip().encode()
APP_SECRET = os.getenv("META_APP_SECRET", "").strip().encode()
VERSION = os.getenv("IG_GRAPH_VERSION", os.getenv("WA_GRAPH_VERSION", "")).strip()
ALLOWED_SENDERS = frozenset(
    sender.strip() for sender in os.getenv("IG_ALLOWED_SENDERS", "").split(",") if sender.strip()
)
ENABLED = any((ACCESS_TOKEN, ACCOUNT_ID, VERIFY_TOKEN, ALLOWED_SENDERS))

if ENABLED and not (
    ACCESS_TOKEN and VERIFY_TOKEN and APP_SECRET
    and re.fullmatch(r"[1-9][0-9]*", ACCOUNT_ID)
    and re.fullmatch(r"v[0-9]+\.[0-9]+", VERSION)
    and all(re.fullmatch(r"[1-9][0-9]*", sender) for sender in ALLOWED_SENDERS)
):
    raise RuntimeError("Check Instagram Unified Login settings before starting the server.")

MESSAGES_URL = f"https://graph.facebook.com/{VERSION}/{ACCOUNT_ID}/messages"
MAX_TEXT_BYTES = 1000
MAX_RECENT_MESSAGES = 4096
RECENT_MESSAGE_SECONDS = 24 * 60 * 60
recent_messages: OrderedDict[str, float] = OrderedDict()


@router.get("/webhook/instagram")
async def verify_webhook(request: Request) -> PlainTextResponse:
    if not ENABLED:
        raise HTTPException(status_code=404)
    params = request.query_params
    challenge = params.get("hub.challenge")
    if (
        params.get("hub.mode") != "subscribe"
        or not hmac.compare_digest(params.get("hub.verify_token", "").encode(), VERIFY_TOKEN)
        or not challenge
    ):
        raise HTTPException(status_code=403, detail="Webhook verification failed")
    logger.info("Instagram webhook verification succeeded")
    return PlainTextResponse(challenge)


@router.post("/webhook/instagram")
async def receive_webhook(request: Request, tasks: BackgroundTasks) -> dict[str, bool]:
    if not ENABLED:
        raise HTTPException(status_code=404)
    body = await request.body()
    expected = b"sha256=" + hmac.new(APP_SECRET, body, hashlib.sha256).hexdigest().encode()
    signature = request.headers.get("x-hub-signature-256", "").encode()
    if not hmac.compare_digest(signature, expected):
        logger.warning("Instagram webhook rejected: invalid signature")
        raise HTTPException(status_code=403, detail="Invalid webhook signature")
    logger.info("Instagram signed webhook received")
    try:
        event = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid webhook payload") from error
    if not isinstance(event, dict) or not isinstance(event.get("entry"), list):
        raise HTTPException(status_code=400, detail="Invalid webhook payload")
    if event.get("object") != "instagram":
        logger.info("Instagram webhook ignored: unexpected object")
        return {"ok": True}

    now = monotonic()
    while recent_messages and next(iter(recent_messages.values())) <= now - RECENT_MESSAGE_SECONDS:
        recent_messages.popitem(last=False)
    for entry in event["entry"]:
        if not isinstance(entry, dict) or str(entry.get("id")) != ACCOUNT_ID:
            logger.warning("Instagram webhook ignored: entry does not match IG_ACCOUNT_ID")
            continue
        messaging = entry.get("messaging")
        if not isinstance(messaging, list):
            logger.info("Instagram webhook ignored: no messaging events")
            continue
        for delivery in messaging:
            if not isinstance(delivery, dict):
                continue
            sender, recipient, message = (delivery.get(key) for key in ("sender", "recipient", "message"))
            if not all(isinstance(item, dict) for item in (sender, recipient, message)):
                continue
            sender_id = str(sender.get("id"))
            if sender_id == ACCOUNT_ID or message.get("is_echo") or message.get("is_self") or message.get("is_deleted"):
                logger.info("Instagram message ignored: outgoing, self or deleted")
                continue
            if str(recipient.get("id")) != ACCOUNT_ID or not re.fullmatch(r"[1-9][0-9]*", sender_id):
                logger.warning("Instagram message ignored: recipient mismatch or invalid sender")
                continue
            if ALLOWED_SENDERS and sender_id not in ALLOWED_SENDERS:
                logger.info("Instagram message ignored: sender outside IG_ALLOWED_SENDERS")
                continue
            text, message_id = message.get("text"), message.get("mid")
            audio = _audio_attachment(message)
            if audio is None and (not isinstance(text, str) or not text.strip()):
                logger.info("Instagram message ignored: no text or voice")
                continue
            if not isinstance(message_id, str) or not message_id or message_id in recent_messages:
                logger.info("Instagram message ignored: missing or duplicate message ID")
                continue
            recent_messages[message_id] = now
            if len(recent_messages) > MAX_RECENT_MESSAGES:
                recent_messages.popitem(last=False)
            if audio is not None:
                logger.info("Instagram voice received: starting transcription")
                tasks.add_task(transcribe_and_reply, sender_id, audio.get("url"))
            else:
                logger.info("Instagram text received: starting translation")
                tasks.add_task(translate_and_reply, sender_id, text)
    return {"ok": True}


def _audio_attachment(message: dict) -> dict | None:
    attachments = message.get("attachments")
    if isinstance(attachments, list):
        for item in attachments:
            if isinstance(item, dict) and item.get("type") == "audio":
                payload = item.get("payload")
                return payload if isinstance(payload, dict) else {}
    return None


def _audio_type(data: bytes, content_type: str) -> str:
    if data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if content_type == "audio/x-m4a":
        return "audio/m4a"
    if content_type in MIME_TYPES:
        return content_type
    raise ValueError("Unsupported Instagram audio")


async def download_voice(source: object) -> tuple[bytes, str]:
    if not isinstance(source, str) or not source or len(source) > 16384:
        raise ValueError("Missing or invalid voice URL")
    url = httpx.URL(source)
    # Signed CDN URLs need no credentials. Check each redirect before requesting it.
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for _ in range(4):
            trusted = url.host in {"lookaside.fbsbx.com", "lookaside.facebook.com", "lookaside.instagram.com"}
            if (url.scheme != "https" or url.userinfo or url.port not in (None, 443)
                    or not (trusted or url.host.endswith((".cdninstagram.com", ".fbcdn.net")))):
                raise ValueError("Unexpected Instagram media host")
            async with client.stream("GET", url) as response:
                if response.has_redirect_location:
                    url = url.join(response.headers["location"])
                    continue
                response.raise_for_status()
                if int(response.headers.get("content-length", "0")) > MAX_AUDIO_BYTES:
                    raise ValueError("Oversized Instagram voice")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                        raise ValueError("Oversized Instagram voice")
                    data.extend(chunk)
                if not data:
                    raise ValueError("Empty Instagram voice")
                mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                audio = bytes(data)
                return audio, _audio_type(audio, mime)
    raise ValueError("Too many Instagram media redirects")


async def transcribe_and_reply(recipient: str, source: object) -> None:
    stage = "download"
    try:
        audio, mime = await download_voice(source)
        stage = "transcription"
        transcript = await transcribe_audio(audio, mime)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as error:
        logger.error("Instagram voice %s failed (%s)", stage, type(error).__name__)
        await send_text(recipient, "ما قدرت أقرأ الفويس. جرّب تسجيل أقصر وأوضح أو ابعت النص.")
        return
    await translate_and_reply(recipient, transcript)


def _text_parts(text: str):
    remaining = text.encode("utf-8").strip()
    while len(remaining) > MAX_TEXT_BYTES:
        # A partial UTF-8 character stays at the start of the next part.
        prefix = remaining[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
        boundary = max(prefix.rfind("\n"), prefix.rfind(" "))
        part = prefix[:boundary] if boundary > len(prefix) // 2 else prefix
        yield part.rstrip()
        remaining = remaining[len(part.encode("utf-8")):].lstrip()
    if remaining:
        yield remaining.decode("utf-8")


async def translate_and_reply(recipient: str, text: str) -> None:
    try:
        reply = await translate_message(text)
    except (httpx.HTTPError, ValueError, RuntimeError) as error:
        logger.error("Instagram translation failed (%s)", type(error).__name__)
        reply = "ما قدرت أترجم الرسالة هسا. جرّب كمان شوي."

    await send_text(recipient, reply)


async def send_text(recipient: str, reply: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            for part in _text_parts(reply):
                response = await post_with_retry(
                    client, MESSAGES_URL, service="instagram",
                    headers={"Authorization": f"Bearer {ACCESS_TOKEN}"},
                    json={"recipient": {"id": recipient}, "message": {"text": part}},
                )
                if not response.is_success:
                    details = response_error(response)
                    code = details.get("code")
                    subcode = details.get("error_subcode")
                    logger.error(
                        "Instagram rejected reply (HTTP %s, code %s, subcode %s)",
                        response.status_code, code if type(code) is int else "unknown",
                        subcode if type(subcode) is int else "unknown",
                    )
                    return
                result = response.json()
                if not isinstance(result, dict) or not result.get("message_id"):
                    logger.error("Instagram response did not confirm message acceptance")
                    return
            logger.info("Instagram reply accepted by Meta")
    except (httpx.RequestError, ValueError) as error:
        logger.error("Instagram reply could not be confirmed (%s)", type(error).__name__)
