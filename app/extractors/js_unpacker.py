"""JavaScript unpacker and string deobfuscator for embedded video players."""

from __future__ import annotations

import base64
import html
import re
from urllib.parse import unquote


_PACKED_RE = re.compile(
    r"eval\s*\(\s*function\s*\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*[dr]\s*\)"
    r".*?return\s+p\s*\}\s*\(\s*"
    r"(['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*"
    r"(['\"])(.*?)\5\s*\.split\s*\(\s*['\"]\|['\"]\s*\)",
    re.DOTALL,
)

_ATOB_RE = re.compile(r"""atob\s*\(\s*(['"])([A-Za-z0-9+/=]{8,})\1\s*\)""")
_HEX_ESC_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_UNI_ESC_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _encode_base(num: int, radix: int) -> str:
    """Convert integer to base-N representation matching Dean Edwards p,a,c,k,e,d."""
    if radix <= 36:
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    else:
        digits = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if num == 0:
        return "0"
    chars: list[str] = []
    n = num
    while n > 0:
        chars.append(digits[n % radix])
        n //= radix
    return "".join(reversed(chars))


def _unescape_js_literal(raw: str, quote_char: str) -> str:
    return (
        raw.replace(f"\\{quote_char}", quote_char)
        .replace("\\\\", "\\")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
    )


def unpack_packed_js(source: str) -> list[str]:
    """Extract and unpack Dean Edwards eval(function(p,a,c,k,e,d)...) blocks."""
    results: list[str] = []
    for match in _PACKED_RE.finditer(source):
        p_quote, p_raw, a_str, c_str, k_quote, k_raw = match.groups()
        try:
            payload = _unescape_js_literal(p_raw, p_quote)
            radix = int(a_str)
            count = int(c_str)
            symtab = _unescape_js_literal(k_raw, k_quote).split("|")
        except Exception:
            continue

        if radix < 2 or radix > 62 or not symtab:
            continue

        lookup: dict[str, str] = {}
        for idx in range(min(count, len(symtab))):
            token = _encode_base(idx, radix) if radix <= 36 else _encode_base_62(idx, radix)
            word = symtab[idx]
            if word:
                lookup[token] = word

        unpacked = re.sub(
            r"\b[0-9a-zA-Z_]+\b",
            lambda m: lookup.get(m.group(0), m.group(0)),
            payload,
        )
        results.append(unpacked)
    return results


def _encode_base_62(num: int, radix: int) -> str:
    """Handle Dean Edwards base-62 token naming where c>=36 uses a-z, A-Z offsets."""
    if num < radix:
        prefix = ""
    else:
        prefix = _encode_base_62(num // radix, radix)
    rem = num % radix
    if rem > 35:
        suffix = chr(rem + 29)
    else:
        suffix = _encode_base(rem, 36)
    return prefix + suffix


def decode_js_escapes(text: str) -> str:
    """Decode common JS escapes, JSON slashes, HTML entities, and inline atob()."""
    cleaned = html.unescape(text)
    cleaned = cleaned.replace("\\/", "/")
    cleaned = _HEX_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), cleaned)
    cleaned = _UNI_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), cleaned)

    def _decode_atob(m: re.Match[str]) -> str:
        raw = m.group(2)
        try:
            padded = raw + "=" * (-len(raw) % 4)
            decoded = base64.b64decode(padded).decode("utf-8", errors="ignore")
            return decoded if decoded else m.group(0)
        except Exception:
            return m.group(0)

    cleaned = _ATOB_RE.sub(_decode_atob, cleaned)

    # Decode %3A%2F%2F style URL encodings when they wrap http(s) links.
    if "http%3A%2F%2F" in cleaned or "https%3A%2F%2F" in cleaned or "http%3a%2f%2f" in cleaned or "https%3a%2f%2f" in cleaned:
        try:
            cleaned = cleaned + "\n" + unquote(cleaned)
        except Exception:
            pass

    return cleaned


def expand_script_variants(text: str) -> list[str]:
    """Return original text plus unpacked and escape-decoded variants for regex scanning."""
    variants: list[str] = [text]
    decoded = decode_js_escapes(text)
    if decoded != text:
        variants.append(decoded)

    # Unpack recursively up to 2 passes (some embeds double-pack).
    frontier = [text]
    for _ in range(2):
        next_frontier: list[str] = []
        for item in frontier:
            for unpacked in unpack_packed_js(item):
                variants.append(unpacked)
                dec_unpacked = decode_js_escapes(unpacked)
                if dec_unpacked != unpacked:
                    variants.append(dec_unpacked)
                next_frontier.append(unpacked)
        if not next_frontier:
            break
        frontier = next_frontier
    return variants
