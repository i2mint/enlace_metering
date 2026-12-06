"""The redactor matches a quoted secret in the encodings a provider's error text uses (#7).

Property-style: for a seeded set of generated secrets, each encoding of each secret
must be redacted, and text that merely resembles it must not.
"""

import html
import json
import random
import re
import string
from urllib.parse import quote

import pytest

pytest.importorskip("fastmcp")
from enlace_metering import middleware as mw_mod  # noqa: E402

_ALPHABETS = {
    "ascii": string.ascii_letters + string.digits + "!'()*-_.~@#$%&+=/?<>\"",
    "latin": "äöüéñßç" + string.ascii_letters,
    "wide": "😀🔑🎉" + string.ascii_letters,
}


def _secrets(seed=7, per_alphabet=25):
    rng = random.Random(seed)
    for name, alphabet in _ALPHABETS.items():
        for _ in range(per_alphabet):
            body = "".join(rng.choice(alphabet) for _ in range(rng.randint(10, 18)))
            # mark the secret so a leftover is unmistakable and a clean text stays clean
            yield f"SK{body}XZ" if name != "ascii" else f"SK!'(*{body}XZ"


SECRETS = list(_SECRET_LIST := _secrets())


def _redact(secret, monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", secret)
    return mw_mod.secret_redactor(headers=dict)


def _js_encode_uri_component(value):
    return quote(value, safe="!'()*")


def _octal(value, *, only=None):
    return "".join(
        f"\\{ord(c):03o}" if ord(c) < 256 and not c.isalnum() and (only is None or c in only) else c
        for c in value
    )


def _surrogates(value):
    return json.dumps(value)  # ensure_ascii writes a non-BMP character as a surrogate pair


ENCODINGS = {
    "raw": lambda v: v,
    "js-uri": _js_encode_uri_component,
    "js-uri-lower": lambda v: re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), _js_encode_uri_component(v)),
    "bytes-repr": lambda v: repr(v.encode()),
    "bytes-repr-in-repr": lambda v: repr(repr(v.encode())),
    "html": html.escape,
    "html-numeric": lambda v: html.escape(v).replace("&#x27;", "&#39;"),
    "html-twice": lambda v: html.escape(html.escape(v)),
    "octal": _octal,
    "octal-quote-only": lambda v: _octal(v, only={'"', "'"}),
    "json": json.dumps,
    "json-in-repr": lambda v: repr(json.dumps(v)),
}


@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
def test_every_encoding_of_a_secret_is_redacted(encoding, monkeypatch):
    for secret in SECRETS:
        quoted = ENCODINGS[encoding](secret)
        redact = _redact(secret, monkeypatch)
        text = f"401 from provider: invalid key {quoted} (tried twice)"
        out = redact(text)
        assert "SK" not in out.replace("<redacted:env:TEST_API_KEY>", ""), (encoding, secret, out)
        assert "<redacted:env:TEST_API_KEY>" in out, (encoding, secret, out)


def test_the_issue_examples(monkeypatch):
    redact = _redact("p@ss!word/12345", monkeypatch)
    assert redact("key p%40ss!word%2F12345 rejected") == "key <redacted:env:TEST_API_KEY> rejected"
    redact = _redact("päss-wörd-12345", monkeypatch)
    assert "<redacted" in redact(repr("päss-wörd-12345".encode()))
    redact = _redact('say"hi"-secret-9', monkeypatch)
    assert "<redacted" in redact("said &amp;quot;" + "say&amp;quot;hi&amp;quot;-secret-9" + "&amp;quot;")
    assert "<redacted" in redact(r"say\042hi\042-secret-9")
    redact = _redact("emoji😀-secret-9", monkeypatch)
    assert "<redacted" in redact(r"emoji😀-secret-9")
    assert "<redacted" in redact(r"emoji\\ud83d\\ude00-secret-9")  # one layer deeper


@pytest.mark.parametrize("secret", SECRETS[::10])
def test_text_that_only_resembles_a_secret_is_left_alone(secret, monkeypatch):
    redact = _redact(secret, monkeypatch)
    for text in ("nothing secret here", secret[:-4] + "ZZZZ", "SK&amp;", "\\042 and \\ud83d alone"):
        assert redact(text) == text


def test_the_matcher_stays_linear_on_hostile_text(monkeypatch):
    import time

    redact = _redact("emoji😀-secret-9", monkeypatch)
    hostile = "\\" * 20000 + "ud83d" + "\\" * 20000 + "u"
    start = time.perf_counter()
    redact(hostile)
    assert time.perf_counter() - start < 2.0
