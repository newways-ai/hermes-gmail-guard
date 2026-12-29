"""Synthetic, offline rendering contracts. Never read credentials or call Gmail."""
import base64
import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import pytest

from app import draft_html as renderer


def _image(index):
    return f'<img alt="" src="https://assets.invalid/{index}.png">'


def _signature():
    return ('<div class="gmail_signature" data-smartmail="gmail_signature">'
            '<table cellpadding="0"><tr><td style="color:rgb(10, 20, 30);font-family:Arial,sans-serif">'
            + _image(1) + '<a href="https://example.invalid/">Synthetic footer</a>'
            + _image(2) + '</td></tr></table></div>')


def _render(html_body="<p>Grüße 🌍</p>", **kwargs):
    headers = EmailMessage()
    headers["To"] = "target@example.invalid"
    headers["Cc"] = "copy@example.invalid"
    headers["Subject"] = "Re: Möglichkeiten"
    headers["In-Reply-To"] = "<1@example.invalid>"
    headers["References"] = "<0@example.invalid> <1@example.invalid>"
    opts = dict(signature=_signature(), sender="sender@example.invalid", body="")
    raw = renderer.render_alternative(headers, html_body=html_body, **(opts | kwargs))
    assert headers.get_payload() is None
    return raw


def _unpack(raw):
    assert re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", raw)
    wire = base64.b64decode(raw, altchars=b"-_", validate=True)
    assert b"\r\n\r\n" in wire and not re.search(rb"(?<!\r)\n|\r(?!\n)", wire)
    msg = BytesParser(policy=policy.strict).parsebytes(wire)
    assert msg.get_content_type() == "multipart/alternative"
    assert msg["Date"] and msg["From"] == "sender@example.invalid"
    assert msg["Subject"] == "Re: Möglichkeiten"
    assert msg["To"] == "target@example.invalid" and msg["Cc"] == "copy@example.invalid"
    assert msg["In-Reply-To"] == "<1@example.invalid>"
    assert msg["References"] == "<0@example.invalid> <1@example.invalid>"
    parts = list(msg.iter_parts())
    assert [p.get_content_type() for p in parts] == ["text/plain", "text/html"]
    for p in parts:
        assert p.get_content_charset() == "utf-8"
        assert p["Content-Transfer-Encoding"] == "base64"
        assert not re.search(rb"(?<!\r)\n|\r(?!\n)", p.get_payload(decode=True))
    return tuple(p.get_content() for p in parts)


@pytest.fixture()
def build_raw(monkeypatch):
    import conftest
    monkeypatch.setenv("TOKENS_DIR", str(conftest.TMP / "guard"))
    from app.server import _build_raw
    return _build_raw


def test_legacy_bytes_unchanged(build_raw):
    original = EmailMessage()
    original["To"] = "target@example.invalid"
    original["Subject"] = "Grüße"
    original.set_content("<b>literal</b>")
    actual = build_raw(original["To"], original["Subject"], "<b>literal</b>", "", "")
    assert base64.urlsafe_b64decode(actual) == original.as_bytes()


def test_existing_formatter_passes_thread_and_addresses(build_raw):
    raw = build_raw("target@example.invalid", "Re: Möglichkeiten", "", "copy@example.invalid", "",
                    "<1@example.invalid>", "<0@example.invalid> <1@example.invalid>",
                    html_body="<p>Text</p>", require_html=True, sender="sender@example.invalid",
                    signature=_signature())
    plain, html = _unpack(raw)
    assert plain.startswith("Text") and html.count(_signature()) == 1


@pytest.mark.parametrize("options", [dict(require_html=True), dict(html_body=""),
                                     dict(html_body="text", sender="sender@example.invalid")])
def test_no_formatter_downgrade(build_raw, options):
    with pytest.raises(renderer.DraftFormatError):
        build_raw("target@example.invalid", "", "plain", "", "", **options)


def test_reuse_recipient_limit_without_exposing_values(build_raw):
    with pytest.raises(renderer.DraftFormatError, match="recipients") as err:
        build_raw(",".join(f"test{i}@example.invalid" for i in range(21)), "", "plain", "", "",
                  html_body="text", sender="sender@example.invalid", signature=_signature())
    assert "example.invalid" not in str(err.value)


def test_original_once_and_derived_text():
    plain, html = _unpack(_render('<p>Grüße 🌍</p><a href="https://example.invalid/a?x=1&amp;y=2">Info</a>'))
    assert plain.startswith("Grüße 🌍") and "Info <https://example.invalid/a?x=1&y=2>" in plain
    assert html.startswith("<div><p>Grüße 🌍</p>")
    assert html.count(_signature()) == 1 and html.rstrip().endswith(_signature())
    assert plain.count("Synthetic footer") == html.count("Synthetic footer") == 1
    assert "assets.invalid" not in plain


def test_explicit_plain_and_boundary_like_input():
    text = "A\n--boundary\r\nContent-Type: text/xml\r\n\r\nA\u0308"
    plain, html = _unpack(_render(body=text))
    assert plain.startswith("A\r\n--boundary\r\nContent-Type: text/xml\r\n\r\nÄ")
    assert "Grüße" not in plain and "Grüße" in html and "text/xml" not in html


@pytest.mark.parametrize("url", ["https://example.invalid", "http://example.invalid/", "mailto:a@example.invalid", "tel:+1000"])
def test_link_schemes(url):
    plain, html = _unpack(_render(f'<a href="{url}">Test</a>'))
    assert url in plain and url in html


def test_embedded_image_schemes():
    raster = base64.b64encode(b"GIF89a" + bytes(10)).decode()
    _, html = _unpack(_render(f'<p>Test<img src="cid:part1"><img src="data:image/gif;base64,{raster}"></p>'))
    assert html.count("<img") == 4


@pytest.mark.parametrize("mutation", [
    '<script>x</script>', '<style>p{color:red}</style>', '<b style="color:red">x</b>',
    '<img src="cid:x" OnError="x">', '<a href="javascript:x">x</a>',
    '<a href="java&#x09;script:x">x</a>', '<a href="&#106;AvAsCrIpT:x">x</a>',
    '<a href="//example.invalid">x</a>', '<a href="mailto:a@example.invalid%0abcc:x">x</a>',
    '<a href="https://example.invalid" href="javascript:x">x</a>',
    '<a href="https://example.invalid" ping="https://example.invalid/">x</a>',
    '<img src="cid:x" srcset="https://example.invalid/">', _image(1),
    '<img src="data:image/svg+xml;base64,QQ==">', '<img src="data:image/png;base64,QQ==">',
    '<svg><a href="javascript:x">x</a></svg>', '<math><mtext><style>x</style></mtext></math>',
    '<iframe srcdoc="x"></iframe>', '<base href="https://example.invalid/">',
    '<!--hidden-->', '<b>' * 49 + '</b>' * 49,
], ids=lambda _: "mutation")
def test_body_mutations_rejected(mutation):
    with pytest.raises(renderer.DraftFormatError) as err:
        _render("<p>private-marker</p>" + mutation)
    assert "private-marker" not in str(err.value) and "invalid/" not in str(err.value)


@pytest.mark.parametrize("value", ["", "  ", "<br>", "\ud800", "\ufffd", "\x00", "ü" * 50_001],
                         ids=["empty", "space", "blank", "surrogate", "replacement", "nul", "bytes"])
def test_bad_or_missing_html_never_downgrades(value):
    with pytest.raises(renderer.DraftFormatError):
        _render(value, body="plain")


@pytest.mark.parametrize("mutation", [
    lambda s: "", lambda s: s + s, lambda s: s.replace(_image(1), ""),
    lambda s: s.replace(_image(1), _image(2)), lambda s: s.replace(_image(1), '<img src="">'),
    lambda s: s.replace("https:", "http:"), lambda s: s.replace("https:", "javascript:"),
    lambda s: s.replace("src=", 'onload="x" src='), lambda s: s.replace("color:", "background-image:"),
    lambda s: s.replace("rgb(10, 20, 30)", "url(https://example.invalid/)"),
    lambda s: s.replace("rgb(10, 20, 30)", r"u\72l(x)"), lambda s: s + "\udfff",
], ids=["missing", "multiple", "one", "same", "empty", "http", "scheme", "event", "property", "url", "escape", "utf8"])
def test_bad_signature_is_not_rewritten_or_leaked(mutation):
    with pytest.raises(renderer.DraftFormatError) as err:
        _render(signature=mutation(_signature()))
    assert "invalid/" not in str(err.value) and "Synthetic" not in str(err.value)


def test_duplicate_signature_rejected_in_either_part():
    with pytest.raises(renderer.DraftFormatError):
        _render("<p>Test</p>" + _signature())
    with pytest.raises(renderer.DraftFormatError):
        _render(body="Test\nSynthetic footer <https://example.invalid/>")
    with pytest.raises(renderer.DraftFormatError):
        _render("<p>Test</p><p>Synthetic footer</p>")
    with pytest.raises(renderer.DraftFormatError):
        _render(signature=("Text" + _image(1) + _image(2)) * 2)


def test_missing_or_multiple_senders():
    for sender in ("", "a@example.invalid,b@example.invalid", "a@example.invalid\r\nBcc: b@example.invalid"):
        with pytest.raises(renderer.DraftFormatError):
            _render(sender=sender)


def test_no_silent_fallback(monkeypatch):
    monkeypatch.setattr(EmailMessage, "add_alternative", lambda *a, **k: None)
    with pytest.raises(renderer.DraftFormatError, match="multipart"):
        _render(body="plain")


def test_normalized_unicode():
    plain, html = _unpack(_render("<p>A&#x308;</p>"))
    assert "Ä" in plain and "Ä" in html


def test_no_partial_output_on_mime_failure(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("private-marker")

    monkeypatch.setattr(EmailMessage, "add_alternative", fail)
    with pytest.raises(renderer.DraftFormatError, match="multipart") as err:
        _render(body="plain")
    assert "private-marker" not in str(err.value)
