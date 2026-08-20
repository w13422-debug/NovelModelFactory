from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DecodeResult:
    text: str
    encoding: str
    had_bom: bool
    used_replacement: bool


_BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


def decode_original_bytes(raw: bytes, explicit_encoding: str | None = None) -> DecodeResult:
    """Decode the original byte sequence without universal-newline translation."""

    if explicit_encoding:
        try:
            return DecodeResult(raw.decode(explicit_encoding), explicit_encoding, False, False)
        except (LookupError, UnicodeDecodeError):
            return DecodeResult(
                raw.decode(explicit_encoding, errors="replace"),
                explicit_encoding,
                False,
                True,
            )
    for marker, codec in _BOMS:
        if raw.startswith(marker):
            try:
                return DecodeResult(raw.decode(codec), codec, True, False)
            except UnicodeDecodeError:
                break
    for codec in ("utf-8", "gb18030"):
        try:
            return DecodeResult(raw.decode(codec), codec, False, False)
        except UnicodeDecodeError:
            continue
    return DecodeResult(raw.decode("gb18030", errors="replace"), "gb18030", False, True)
