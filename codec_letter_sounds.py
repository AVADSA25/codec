"""Spelling to sounds, for names the speech dictionary does not know (docs/BUYER-SPEECH-SERVER-DESIGN.md).

Kokoro reads a word from misaki's dictionary. A word that is not in it is normally sounded out by
espeak, which is GPL and does not ship in the paid app; with nothing in its place the word is left out
of the speech. This is our own small table: the longest spelling first, one stress on the first vowel.
It is a guess from English spelling, so an unusual name may sound a little wrong, but it is spoken.

Standard library only. The symbols are the ones Kokoro's own vocabulary knows.
"""
import unicodedata

SOUNDS = {
    "tion": "ʃən", "sion": "ʒən", "ture": "ʧəɹ", "ough": "O", "augh": "ɔ", "eigh": "A",
    "igh": "I", "sch": "ʃ", "tch": "ʧ", "dge": "ʤ",
    "ch": "ʧ", "sh": "ʃ", "ph": "f", "th": "θ", "wh": "w", "kh": "k", "ck": "k", "qu": "kw", "ng": "ŋ",
    "gn": "n", "kn": "n", "wr": "ɹ",
    "ee": "i", "ea": "i", "oo": "u", "ou": "W", "ow": "W", "oi": "Y", "oy": "Y", "ai": "A", "ay": "A",
    "ei": "A", "ey": "i", "ie": "i", "au": "ɔ", "aw": "ɔ", "oa": "O", "ue": "u", "ui": "u", "eu": "u",
    "ew": "u", "io": "iO", "ia": "iə", "ae": "A", "ao": "W",
    "ar": "ɑɹ", "er": "əɹ", "ir": "ɜɹ", "or": "ɔɹ", "ur": "ɜɹ",
    "a": "æ", "e": "ɛ", "i": "ɪ", "o": "ɑ", "u": "ʌ", "y": "i",
    "c": "k", "g": "ɡ", "j": "ʤ", "q": "k", "r": "ɹ", "x": "ks",
}
_SOFT = {"c": "s", "g": "ʤ"}                                   # before e, i or y
_LAST = {"æ": "ə", "ɪ": "i", "ɑ": "O", "ʌ": "u"}               # a vowel that ends the word
_FOLD = str.maketrans({"ß": "ss", "æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "đ": "d", "ð": "d",
                       "þ": "th", "ı": "i"})
_VOWELS = set("æɛɪɑʌiuOWIAYɔɜə")


def letters(word):
    """The word as plain a-z: accents dropped, anything else left out."""
    folded = unicodedata.normalize("NFKD", str(word or "").lower().translate(_FOLD))
    return "".join(c for c in folded if "a" <= c <= "z")


def sounds(word):
    """The sounds of one word, or "" when it holds no Latin letter."""
    w, out, i = letters(word), [], 0
    if w[:1] == "x":                                            # Xiaomi, Xavier
        out.append("z")
        i = 1
    while i < len(w):
        c, after = w[i], w[i + 1:i + 2]
        if i and c == w[i - 1] and c not in "aeiou":            # a doubled consonant is said once
            i += 1
            continue
        if c == "e" and i == len(w) - 1 and len(w) > 3 and w[i - 1] not in "aeiou":   # silent e
            break
        if c in _SOFT and after and after in "eiy" and w[i:i + 2] not in SOUNDS:
            out.append(_SOFT[c])
            i += 1
            continue
        for n in (4, 3, 2, 1):
            part = w[i:i + n]
            if len(part) == n and part in SOUNDS:
                out.append(SOUNDS[part])
                i += n
                break
        else:
            out.append(c)
            i += 1
    if out and w[-1:] in ("a", "i", "o", "u"):
        out[-1] = _LAST.get(out[-1], out[-1])
    said = "".join(out)
    for k, c in enumerate(said):
        if c in _VOWELS:
            return said[:k] + "ˈ" + said[k:]
    return said
