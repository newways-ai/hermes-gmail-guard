"""Integration tests: create_draft with real text/html + exactly one original sendAs signature.

Synthetic fixtures only. No network, no real account, no signature content in assertions
beyond the fake fixture itself.
"""
import base64
import time
from email import policy
from email.parser import BytesParser

import pytest

from common import store
from common.tokens import SCOPE_COMPOSE
import fake_gmail

# Synthetic Gmail-style signature: exactly one marker, two distinct https images.
SIG = (
    '<div data-smartmail="gmail_signature">'
    '<table role="presentation"><tr>'
    '<td><img src="https://cdn.example.test/portrait.png" alt="p" width="64"></td>'
    '<td><div style="color: #BB08CD; font-weight: bold;">Test Person</div>'
    '<a href="https://example.test" target="_blank" rel="noopener">example.test</a><br>'
    '<a href="mailto:me@example.test">me@example.test</a>'
    "</td></tr></table>"
    '<img src="https://cdn.example.test/logo.png" alt="l" width="120">'
    "</div>"
)
BODY = '<p>Hallo Team,</p><p>siehe <a href="https://docs.example.test/route">Fahrplan</a>.</p><p>Danke</p>'


@pytest.fixture()
def S(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENS_DIR", str(__import__("conftest").TMP / "guard"))
    import app.server as server
    fake = fake_gmail.Fake()
    fake._signature = SIG
    monkeypatch.setattr(server, "build", lambda *a, **k: fake)
    monkeypatch.setattr(server, "SIG_CACHE_DIR", tmp_path / "sigcache")
    monkeypatch.setattr(server, "_SIG_MEM", {})
    with store.db() as con:
        for t in ("audit", "approvals", "bulk_jobs", "hermes_drafts", "settings"):
            con.execute(f'DELETE FROM {t}')
    server.FAKE = fake
    return server


def _decode(S, draft_id):
    raw = S.FAKE._drafts[draft_id]["message"]["raw"]
    return BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))


def test_plain_draft_is_unchanged_text_only(S):
    r = S.create_draft("privat", "kunde@firma.de", "Betreff", "Nur Text")
    msg = _decode(S, r["draft_id"])
    assert msg.get_content_type() == "text/plain"
    assert "Nur Text" in msg.get_content()
    assert "format" not in r
    assert S.FAKE.sig_calls == []


def test_html_draft_is_multipart_with_exactly_one_signature(S):
    r = S.create_draft("privat", "kunde@firma.de", "Betreff", "", html_body=BODY, require_html=True)
    assert r["status"] == "ENTWURF_ANGELEGT"
    assert r["format"] == "text/html+Signatur"
    msg = _decode(S, r["draft_id"])
    assert msg.get_content_type() == "multipart/alternative"
    plain, html = msg.iter_parts()
    assert plain.get_content_type() == "text/plain"
    assert html.get_content_type() == "text/html"
    html_payload = html.get_content()
    assert html_payload.count("portrait.png") == 1  # exactly one signature copy
    assert "Fahrplan" in html_payload  # clickable link preserved
    assert 'href="https://docs.example.test/route"' in html_payload
    assert msg["From"].addresses[0].addr_spec == "oliver@example.com"
    # Sender alias asked exactly once, by its connected email address, field-masked.
    assert S.FAKE.sig_calls == ["oliver@example.com"]
    assert S.FAKE.sig_fields == ["signature"]
    # Plain alternative derives visible text and repeats the signature as text.
    assert "Test Person" in plain.get_content()


def test_audit_stays_free_of_signature_content(S):
    r = S.create_draft("privat", "kunde@firma.de", "Betreff", "", html_body=BODY)
    with store.db() as con:
        rows = con.execute("SELECT detail FROM audit WHERE action='create_draft'").fetchall()
    detail = "".join(row[0] for row in rows)
    assert "<img" not in detail
    assert "cdn.example.test" not in detail
    assert "kunde@firma.de" in detail  # recipient marker remains, as before


def test_signature_is_cached_memory_then_file_then_refetched(S, monkeypatch):
    for _ in range(3):
        S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert len(S.FAKE.sig_calls) == 1  # memory cache serves repeats
    S._SIG_MEM.clear()  # age out memory only
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert len(S.FAKE.sig_calls) == 1  # file cache (written by first fetch) serves
    (S.SIG_CACHE_DIR / "sendas-privat.json").unlink()
    S._SIG_MEM.clear()
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert len(S.FAKE.sig_calls) == 2  # nothing cached left -> one fresh API read


def test_corrupt_cache_file_degrades_gracefully(S):
    S.SIG_CACHE_DIR.mkdir(exist_ok=True)
    (S.SIG_CACHE_DIR / "sendas-privat.json").write_text("{broken", encoding="utf-8")
    S._SIG_MEM.clear()
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert len(S.FAKE.sig_calls) == 1  # API fallback worked, no crash


def test_refresh_accounts_invalidates_cached_signature(S, monkeypatch):
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    S.refresh = True
    S._SIG_MEM.clear()
    orig_time = time.time
    monkeypatch.setattr(time, "time", lambda: orig_time() + 999_999)  # age memory + file
    S._SIG_MEM.clear()
    S._refresh_accounts()  # profile switch also wipes memory by design
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert len(S.FAKE.sig_calls) == 2


def test_profile_switch_changes_email_so_file_cache_misses(S, monkeypatch, tmp_path):
    acc = S.ACCOUNTS["privat"]
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert len(S.FAKE.sig_calls) == 1
    S._SIG_MEM.clear()
    monkeypatch.setattr(acc, "email", "other@example.com")
    S.create_draft("privat", "kunde@firma.de", "B", "", html_body=BODY)
    assert S.FAKE.sig_calls[-1] == "other@example.com"  # new alias, no stale reuse


def test_require_html_without_body_aborts_before_any_call(S):
    with pytest.raises(ValueError, match="html_body"):
        S.create_draft("privat", "kunde@firma.de", "B", "Text", require_html=True)
    assert S.FAKE.sig_calls == []
    assert not S.FAKE._drafts


def test_missing_signature_blocks_the_whole_draft(S):
    S.FAKE._signature = None
    with pytest.raises(RuntimeError, match="[Ss]ignatur"):
        S.create_draft("privat", "kunde@firma.de", "B", "Text", html_body=BODY, require_html=True)
    assert not S.FAKE._drafts  # no silent plain-text fallback draft


def test_permission_error_is_reported_verbatim_without_draft(S):
    S.FAKE._sig_error = RuntimeError("Gmail-Fehler 403: insufficientPermissions")
    with pytest.raises(RuntimeError, match="OAuth"):
        S.create_draft("privat", "kunde@firma.de", "B", "Text", html_body=BODY)
    assert not S.FAKE._drafts


def test_account_without_read_or_modify_scope_aborts(S, monkeypatch):
    acc = S.ACCOUNTS["privat"]
    monkeypatch.setattr(acc, "scopes", [SCOPE_COMPOSE])
    with pytest.raises((RuntimeError, PermissionError)):
        S.create_draft("privat", "kunde@firma.de", "B", "Text", html_body=BODY)
    assert S.FAKE.sig_calls == []
    assert not S.FAKE._drafts


def test_body_containing_its_own_signature_block_is_rejected(S):
    sneaky = BODY + '<div data-smartmail="gmail_signature"><img src="https://x.test/1.png">' \
                    '<img src="https://x.test/2.png"></div>'
    with pytest.raises(ValueError):
        S.create_draft("privat", "kunde@firma.de", "B", "Text", html_body=sneaky)
    assert not S.FAKE._drafts
