"""Bounded images for chat messages. No URL fetching or client-selected file paths."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import threading

from .execution import reverse_lines

MAX_BODY = 6 * 1024 * 1024
MAX_IMAGES = 4
MAX_BYTES = 4 * 1024 * 1024
MAX_ROW = 8 * 1024 * 1024
_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
_PIXELS = 20_000_000
_DECODE = threading.BoundedSemaphore(2)


def _decode(value, *, limit=MAX_BYTES):
    if not isinstance(value, str) or len(value) > limit * 4 // 3 + 100:
        raise ValueError("size")
    header, sep, content = value.partition(",")
    if not sep or header not in {"data:" + mime + ";base64" for mime in _FORMATS.values()}:
        raise ValueError("image type")
    raw = base64.b64decode(content, validate=True)
    if not raw or len(raw) > limit:
        raise ValueError("size")
    return header[5:-7], raw


def _open(raw, mime):
    from PIL import Image
    img = Image.open(io.BytesIO(raw), formats=list(_FORMATS))
    if (_FORMATS.get(img.format) != mime or max(img.size) > 12000
            or img.width * img.height > _PIXELS or getattr(img, "is_animated", False)):
        img.close()
        raise ValueError("image dimensions")
    return img


def inputs(values):
    """Only accept small, decodable in-band images. Leave text-only sends unchanged."""
    if not isinstance(values, list) or len(values) > MAX_IMAGES:
        raise ValueError("count")
    images = []
    remaining = MAX_BYTES
    for value in values:
        mime, raw = _decode(value, limit=remaining)
        with _DECODE, _open(raw, mime) as img:
            img.load()
        images.append({"type": "image", "url": value})
        remaining -= len(raw)
    return images


def parts(record):
    """Recognize public chat attachments, never tool output or Markdown file links."""
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return []
    p = record.get("payload") or {}
    if not isinstance(p, dict):
        return []
    kind = p.get("type")
    item = p.get("item") or {}
    result = []
    if kind == "item_completed" and isinstance(item, dict):
        if item.get("type") in ("UserMessage", "AgentMessage") and isinstance(item.get("content"), list):
            for part in item["content"]:
                if isinstance(part, dict) and part.get("type") in (
                        "image", "Image", "input_image", "output_image", "local_image", "localImage", "LocalImage"):
                    result.append(part.get("url") or part.get("image_url"))
        elif item.get("type") in ("ImageGeneration", "imageGeneration") and item.get("result"):
            result.append(_generated(item.get("result")))
    elif kind == "user_message":
        for key in ("images", "local_images"):
            if isinstance(p.get(key), list):
                result.extend(p[key] if key == "images" else [None] * len(p[key]))
    elif kind == "image_generation_end" and p.get("result"):
        result.append(_generated(p.get("result")))
    return result[:12]


def _generated(value):
    if not isinstance(value, str) or value.startswith("data:"):
        return value
    return "data:image/png;base64," + value


def _signature(key, identity, pos, index, fingerprint):
    data = f"{identity!r}:{pos}:{index}:{fingerprint}".encode()
    return hmac.new(key, data, hashlib.sha256).hexdigest()[:32]


def references(key, identity, row):
    return [f"{row['id']}.{i}." + _signature(key, identity, int(row["id"]), i, row["_fingerprint"])
            for i in range(row.get("_images", 0))]


def _adjacent_image(stream, pos, record, index, count):
    # Codex writes the inline user input directly before its public
    # UserMessage item. Ignore all other fields and all other event types.
    if not pos or (record["payload"].get("item") or {}).get("type") != "UserMessage":
        return None
    for distance, line in reverse_lines(stream, pos, limit=MAX_ROW, max_line=MAX_ROW):
        if not line:
            continue
        if distance > len(line) + 2:
            return None
        previous = json.loads(line)
        body = previous.get("payload") or {}
        if (previous.get("type") != "response_item" or body.get("type") != "message"
                or body.get("role") != "user"):
            return None
        images = [field.get("image_url") for field in body.get("content") or []
                  if isinstance(field, dict) and field.get("type") == "input_image"]
        return images[index] if len(images) == count else None
    return None


def preview(path, tid, key, token, *, large=False):
    if not isinstance(token, str) or not re.fullmatch(r"\d{1,18}\.\d{1,2}\.[a-f0-9]{32}", token, re.ASCII):
        raise ValueError("image handle")
    pos, index, signature = token.split(".")
    pos, index = int(pos), int(index)
    with _DECODE, path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        identity = (tid, str(path), stat.st_dev, stat.st_ino)
        if pos >= stat.st_size:
            raise ValueError("image no longer available")
        stream.seek(pos)
        line = stream.readline(MAX_ROW+1).rstrip(b"\n")
        fingerprint = hashlib.sha256(line).hexdigest()
        if len(line) > MAX_ROW or not hmac.compare_digest(
                signature, _signature(key, identity, pos, index, fingerprint)):
            raise ValueError("image no longer available")
        record = json.loads(line)
        values = parts(record)
        if not 0 <= index < len(values):
            raise ValueError("image not present")
        value = values[index] or _adjacent_image(stream, pos, record, index, len(values))
        mime, raw = _decode(value, limit=MAX_ROW)
        from PIL import Image, ImageOps
        with _open(raw, mime) as img:
            side = 2560 if large else 300
            img.thumbnail((side, side), Image.Resampling.LANCZOS)
            out = ImageOps.exif_transpose(img).convert("RGBA" if "A" in img.getbands() else "RGB")
            out.info.clear()
            buf = io.BytesIO()
            out.save(buf, "WEBP", quality=91 if large else 79)
            return "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode()
