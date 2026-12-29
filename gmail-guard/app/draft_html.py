"""Pure HTML email rendering. No Gmail client, storage or delivery operations."""
import base64
import re
import unicodedata
from copy import deepcopy
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate
from urllib.parse import urlsplit

import html5lib


MAX_BYTES = 100_000  # Per HTML fragment, including any embedded images.
_TAGS = set("a b blockquote br code div em h1 h2 h3 h4 h5 h6 hr i img li ol p pre s span strong u ul".split())
_SIGNATURE_TAGS = _TAGS | set("center font small sub sup table tbody td th thead tfoot tr".split())
_ATTRIBUTES = {"a": {"href", "title"}, "img": {"src", "alt", "width", "height", "title"}}
_SIGNATURE_ATTRIBUTES = {
    "a": {"target", "rel"}, "font": {"face", "color", "size"},
    "table": {"border", "cellpadding", "cellspacing", "role"},
    "td": {"colspan", "rowspan"}, "img": {"border", "data-aii", "data-os"},
}
_PRESENTATION = {"dir", "style", "class", "data-smartmail", "align", "valign", "bgcolor", "width", "height"}
_CSS = set("""color background-color font font-size font-weight font-style font-family line-height
    text-decoration text-align text-transform vertical-align white-space letter-spacing word-spacing
    width min-width max-width height min-height max-height display border-collapse border-spacing
    border-radius border-color border-style border-width overflow-wrap word-break box-sizing""".split())
_CSS.update(prop + side for prop in ("padding", "margin", "border")
            for side in ("", "-bottom", "-top", "-left", "-right"))
_BLOCKS = set("blockquote br div h1 h2 h3 h4 h5 h6 hr li p pre table tr".split())


class DraftFormatError(ValueError):
    """Fixed, content-free messages only. Never include a parser diagnostic."""


def _check_text(value, limit):
    if not isinstance(value, str) or not value.strip():
        raise DraftFormatError("Missing or empty draft fragment.")
    if len(value) > limit or len(value.encode("utf-8", errors="surrogatepass")) > limit:
        raise DraftFormatError("Draft fragment exceeds byte limit.")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffd]", value):
        raise DraftFormatError("Invalid UTF-8 or control character in draft.")


def _url(value, *, image=False, signature=False):
    if not value or re.search(r'[\s\x00-\x1f\x7f\\<>"\u200b-\u200f\ufeff]', value):
        return False
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https"):
            if image and (not signature or parts.scheme != "https"):
                return False
            return bool(parts.hostname and parts.username is None and parts.port != 0)
        if not image:
            return (parts.scheme in ("mailto", "tel") and not parts.netloc and bool(parts.path)
                    and not re.search("%0[ad]", value, re.I))
        if parts.scheme == "cid":
            return bool(re.fullmatch(r"[a-zA-Z0-9._+@%-]+", value[4:]))
        # Only inert raster formats. Never accept arbitrary data: or SVG.
        prefix, _, data = value.partition(",")
        magic = {"data:image/png;base64": b"\x89PNG\r\n\x1a\n", "data:image/jpeg;base64": b"\xff\xd8\xff",
                 "data:image/gif;base64": b"GIF8"}.get(prefix.lower())
        return bool(magic and base64.b64decode(data, validate=True).startswith(magic))
    except ValueError:
        return False


def _check_style(style):
    # Signature only. No CSS escapes, comments, external resources or functions other than colors.
    for declaration in style.split(";"):
        if not declaration.strip():
            continue
        key, _, value = declaration.partition(":")
        value = re.sub(r"rgba?\([0-9.,% ]+\)", "color", value, flags=re.I)
        if key.strip().lower() not in _CSS or not re.fullmatch(r'''[a-zA-Z0-9 .,_%#'"-]+''', value):
            raise DraftFormatError("Unsupported inline signature style.")


def _fragment(source, *, signature=False):
    _check_text(source, MAX_BYTES)
    if source.count("<") > 2000:
        raise DraftFormatError("HTML fragment too complex.")
    try:
        tree = html5lib.HTMLParser(strict=True, namespaceHTMLElements=False).parseFragment(source)
    except Exception:
        raise DraftFormatError("Malformed HTML fragment.") from None
    images = []
    markers = 0
    pending = [(child, 1) for child in tree]
    while pending:
        node, depth = pending.pop()
        tag, attrs = node.tag, node.attrib
        if depth > 48 or tag not in (_SIGNATURE_TAGS if signature else _TAGS):
            raise DraftFormatError("Unsupported HTML element or nesting depth.")
        allowed = _ATTRIBUTES.get(tag, set())
        if signature:
            allowed = allowed | _PRESENTATION | _SIGNATURE_ATTRIBUTES.get(tag, set())
        if attrs.keys() - allowed:
            raise DraftFormatError("Unsupported HTML attribute.")
        if "style" in attrs:
            _check_style(attrs["style"])
        if tag == "a" and not _url(attrs.get("href")):
            raise DraftFormatError("Missing or unsafe link target.")
        if tag == "img":
            if not _url(attrs.get("src"), image=True, signature=signature):
                raise DraftFormatError("Missing or unsafe image source.")
            images.append(attrs["src"])
        if "gmail_signature" in attrs.get("class", "").split() or attrs.get("data-smartmail") == "gmail_signature":
            markers += 1
        pending.extend((child, depth + 1) for child in node)
    half = len(images) // 2
    if signature and (markers > 1 or (half >= 2 and images[:half] == images[half:])):
        raise DraftFormatError("Multiple signature blocks.")
    if signature and len(set(images)) < 2:
        raise DraftFormatError("Incomplete signature: two distinct image sources required.")
    return tree, set(images)


def _plain(node, *, links=True):
    chunks = [node.text or ""]
    for child in node:
        text = _plain(child, links=links)
        if links and child.tag == "a" and child.attrib["href"] != text.strip():
            text += " <" + child.attrib["href"] + ">"
        if child.tag in _BLOCKS:
            text = "\n" + text + "\n"
        elif child.tag in ("td", "th"):
            text += " "
        chunks.extend((text, child.tail or ""))
    return "".join(chunks)


def _text(tree):
    return re.sub(r"\n[ \n]*\n", "\n\n", re.sub(r"[ \t\xa0]+", " ", _plain(tree))).strip()


def render_alternative(headers: EmailMessage, *, sender: str, body: str, html_body: str,
                       signature: str) -> str:
    """Serialize an already addressed message. Only pass the matched sendAs signature here."""
    if not sender:
        raise DraftFormatError("Missing signature sender.")
    if not signature:
        raise DraftFormatError("Missing sendAs signature.")
    if not html_body:
        raise DraftFormatError("HTML body required.")
    draft, inline = _fragment(html_body)
    for node in draft.iter():
        if node.text:
            node.text = unicodedata.normalize("NFC", node.text)
        if node.tail:
            node.tail = unicodedata.normalize("NFC", node.tail)
    original, images = _fragment(signature, signature=True)
    derived, footer = _text(draft), _text(original)
    if body:
        _check_text(body, 200_000)
    plain = body if body and body.strip() else derived
    if not derived or not footer:
        raise DraftFormatError("Missing visible body or signature text.")
    if len(plain) > 50_000:
        raise DraftFormatError("Plain alternative exceeds character limit.")
    visible = " ".join(_plain(original, links=False).split())
    candidates = (" ".join(_plain(draft, links=False).split()), " ".join(plain.split()))
    if inline & images or (visible and any(part.endswith(visible) for part in candidates)) or (
            " ".join(footer.split()) in " ".join(plain.split())):
        raise DraftFormatError("Body already contains signature content.")
    try:
        clean = html5lib.serialize(draft, quote_attr_values="always", omit_optional_tags=False,
                                   escape_lt_in_attrs=True)
        # Close all caller markup before inserting the validated Gmail fragment verbatim.
        html = f"<div>{clean}</div><br>{signature}"
        msg = deepcopy(headers)
        msg.policy = policy.SMTP
        msg["From"] = Address(addr_spec=sender)
        msg["Date"] = formatdate(usegmt=True)
        msg.set_content(unicodedata.normalize("NFC", plain) + "\n\n" + footer, charset="utf-8", cte="base64")
        msg.add_alternative(html, subtype="html", charset="utf-8", cte="base64")
        if (msg.get_content_type() != "multipart/alternative" or
                [p.get_content_type() for p in msg.iter_parts()] != ["text/plain", "text/html"]):
            raise DraftFormatError("Incomplete multipart draft.")
        return base64.urlsafe_b64encode(msg.as_bytes(policy=policy.SMTP)).decode("ascii")
    except Exception:
        raise DraftFormatError("Could not render multipart draft.") from None
