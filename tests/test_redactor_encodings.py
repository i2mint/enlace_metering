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


def _octal_short(value):
    """Short octal (``\\42``) where the next character cannot be read as a digit of it."""
    out = []
    for i, c in enumerate(value):
        if ord(c) < 64 and not c.isalnum():
            nxt = value[i + 1 : i + 2]
            out.append(f"\\{ord(c):o}" if not nxt or nxt not in "01234567" else f"\\{ord(c):03o}")
        else:
            out.append(c)
    return "".join(out)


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
    # forms a different encoder writes (review of the first version)
    "html-no-quote-escape": lambda v: html.escape(v, quote=False).replace('"', "&#34;"),
    "html-decimal-refs": lambda v: "".join(f"&#{ord(c)};" if not c.isalnum() else c for c in v),
    "html-hex-refs": lambda v: "".join(f"&#x{ord(c):X};" if not c.isalnum() else c for c in v),
    "html-numeric-twice": lambda v: html.escape(v).replace("&#x27;", "&#39;").replace("&", "&amp;"),
    "percent-every-symbol": lambda v: "".join(
        c if c.isalnum() and c.isascii() else "".join(f"%{b:02X}" for b in c.encode()) for c in v
    ),
    "percent-tilde-and-parens": lambda v: quote(v, safe="").replace("~", "%7E").replace("(", "%28"),
    "octal-short": lambda v: _octal_short(v),
    "octal-utf8-bytes": lambda v: "".join(
        "".join(f"\\{b:03o}" for b in c.encode()) if not c.isascii() else c for c in v
    ),
    "bytes-repr-upper-hex": lambda v: "".join(
        "".join(f"\\x{b:02X}" for b in c.encode()) if not c.isascii() else c for c in v
    ),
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


def test_a_near_miss_inside_an_encoding_is_left_alone(monkeypatch):
    redact = _redact('SK-say"hi"-emoji😀-end', monkeypatch)
    for text in (
        "SK-say&quoX;hi&quot;-emoji&#128512;-end",  # one entity broken
        r'SK-say\043hi\042-emoji\ud83d\ude00-end',  # \043 is #, not "
        r'SK-say\042hi\042-emoji\ud83d\ude01-end',  # the low surrogate is off by one
        "SK-say%23hi%22-emoji%F0%9F%98%80-end",  # %23 is #, not "
    ):
        assert redact(text) == text, text
    for text in (
        "SK-say&quot;hi&quot;-emoji&#128512;-end",
        r'SK-say\042hi\042-emoji\ud83d\ude00-end',
        "SK-say%22hi%22-emoji%F0%9F%98%80-end",
    ):
        assert redact(text) == "<redacted:env:TEST_API_KEY>", text


def test_the_matcher_stays_linear_on_hostile_text(monkeypatch):
    import time

    redact = _redact("emoji😀-secret-9", monkeypatch)
    def cost(n):  # starts like the secret, so every alternative really runs
        hostile = ("emoji" + "\\" * 15 + "ud83d" + "\\" * 20 + "&amp;" * 3 + "%F0") * n
        start = time.perf_counter()
        redact(hostile)
        return time.perf_counter() - start

    cost(50)  # warm the pattern
    small, large = min(cost(500) for _ in range(3)), min(cost(2000) for _ in range(3))
    assert large < 12 * small + 0.05  # linear is 4x; a blow-up is orders more
