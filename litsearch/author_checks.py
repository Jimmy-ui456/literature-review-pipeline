"""Compare names and publication years without changing the cited work or byline."""
from __future__ import annotations

import re
import unicodedata
from itertools import combinations


def _joined_name(text: str, family: str, given: str) -> bool:
    """Accept an explicitly supplied Han surname and given name written together."""
    return bool(family and given and text == family + given and re.fullmatch(r"[\u3400-\u9fff]+", text))


def validate_names(payload: dict, source: str) -> None:
    """An omitted byline is distinct from broken fields coerced to strings."""
    if source == "crossref":
        data = payload
        names = ("given", "family", "name")
    else:
        data = payload.get("authorList", {})
        names = ("firstName", "lastName", "collectiveName", "fullName")
    if not isinstance(data, dict) or not isinstance(data.get("author", []), list):
        raise ValueError("来源的作者列表格式无效")
    fields = (*names, "suffix", "initials")
    for item in data.get("author", []):
        if (not isinstance(item, dict) or any(k in item and not isinstance(item[k], str) for k in fields)
                or not any(item.get(k, "").strip() for k in names)):
            raise ValueError("来源的作者信息格式无效")
        if source == "europepmc" and item.get("lastName"):
            _validate_indexed_name(item)


def _spelling(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text)))


def _words(text: str) -> tuple[str, ...]:
    return tuple(word.casefold() for word in _spelling(text))


def _validate_indexed_name(item):
    family = _words(item["lastName"])
    given = _spelling(item.get("firstName", ""))
    full = _words(item.get("fullName", ""))
    initials = "".join(_spelling(item.get("initials", ""))).casefold()
    if given and initials:
        # An index may omit part of a multipart given name (e.g. Xin'an
        # indexed as X), or give only the last of several given names.
        expected = "".join(w[0] for w in given).casefold()
        if ((len(initials) == len(expected) and initials != expected)
                or given[0][0].casefold() not in initials):
            raise ValueError("来源的名字与缩写不符")
    if not full or full == family or _joined_name(
            item["fullName"].strip(), item["lastName"].strip(), item.get("firstName", "").strip()):
        return
    n = len(family)
    if not n or (full[:n] != family and full[-n:] != family):
        raise ValueError("来源的作者姓氏与署名不符")
    rest = full[n:] if full[:n] == family else full[:-n]
    if len(rest) > 1 and rest[-1] in {"jr", "sr", "ii", "iii", "iv"}:
        rest = rest[:-1]
    if not (given or initials) or (initials and "".join(rest) == initials):
        return
    parts = {"family": item["lastName"], "given": item.get("firstName") or item["initials"],
             "suffix": item.get("suffix", "")}
    if not _display_matches(item["fullName"], parts):
        raise ValueError("来源的作者名字与署名不符")


def _given(left, right):
    """Allow initials on one side. Two expanded forms must agree, even with identical initials."""
    if not left or not right:
        return False
    if len(left) != len(right):
        # An index may concatenate the initials of a multipart given name.
        short, long = sorted((left, right), key=len)
        return (len(short) == 1 and short[0].isupper()
                and short[0].casefold() == "".join(word[0] for word in long).casefold())
    return all(a.casefold() == b.casefold() or (min(len(a), len(b)) == 1 and a[0].casefold() == b[0].casefold())
               for a, b in zip(left, right, strict=True))


def _given_matches(spelling, parts):
    """Use explicitly indexed initials for omitted middle initials, never infer a full name."""
    given = _spelling(parts["given"])
    if _given(spelling, given):
        return True
    initials = parts.get("initials", "")
    if not given or not initials.isalpha() or not initials.isupper() or not len(given) < len(initials) <= 6:
        return False
    if not initials.startswith("".join(w[0] for w in given).upper()):
        return False
    if spelling == (initials,):
        return True
    return (len(spelling) == len(initials)
            and _given(spelling[:len(given)], given)
            and tuple(w.upper() for w in spelling[len(given):]) == tuple(initials[len(given):]))


def _display_matches(text, parts):
    """Only an explicit family name can anchor an initial or a change in display order."""
    if _joined_name(text.strip(), parts["family"], parts["given"]):
        return True
    family = _words(parts["family"])
    spelling, words = _spelling(text), _words(text)
    suffix = _words(parts.get("suffix", ""))
    if suffix and words[-len(suffix):] == suffix:
        words = words[:-len(suffix)]
        spelling = spelling[:-len(suffix)]
    n = len(family)
    if not n or len(words) <= n:
        return False
    if "," in text:
        return _words(text.split(",", 1)[0]) == family and _given_matches(spelling[n:], parts)
    return ((words[:n] == family and _given_matches(spelling[n:], parts))
            or (words[-n:] == family and _given_matches(spelling[:-n], parts)))


def _personal(parts):
    return bool(parts.get("family") and parts.get("given") and not parts.get("literal"))


def _comma_name(display):
    if display.count(",") != 1:
        return {}
    family, given = display.split(",")
    return {"family": family.strip(), "given": given.strip()}


def lead_matches(left, right, left_parts=(), right_parts=()):
    """Compare the first named contributors. Never match on a shared token or a later coauthor."""
    if not left or not right:
        return True
    a, b = _words(left[0]), _words(right[0])
    p = left_parts[0] if left_parts else _comma_name(left[0])
    q = right_parts[0] if right_parts else _comma_name(right[0])
    if not a or not b:
        return False
    if p.get("literal") or q.get("literal"):
        return a == b
    if _personal(p) and _personal(q):
        if p.get("suffix") and q.get("suffix") and _words(p["suffix"]) != _words(q["suffix"]):
            return False
        return (_words(p["family"]) == _words(q["family"])
                and (_given_matches(_spelling(p["given"]), q) or _given_matches(_spelling(q["given"]), p)))
    if _personal(q):
        return _display_matches(left[0], q)
    if _personal(p):
        return _display_matches(right[0], p)
    # With display strings alone, require the entire spelling. The only
    # order exception is a surname and a single initial.
    return (any(len(w) > 1 for w in a)
            and (a == b or (len(a) == 2 and min(map(len, a)) == 1 and a == b[::-1])))


def _byline_difference(a, b) -> int | None:
    """Compare the whole sequence only when both providers give explicit name parts."""
    left, right = a["remote_authors"], b["remote_authors"]
    lp, rp = a["remote_author_parts"], b["remote_author_parts"]
    if not lead_matches(left, right, lp, rp):
        return 1
    if (len(lp) != len(left) or len(rp) != len(right)
            or not all(_personal(p) or p.get("literal") for seq in (lp, rp) for p in seq)):
        return None
    for i in range(1, min(len(left), len(right))):
        if not lead_matches((left[i],), (right[i],), (lp[i],), (rp[i],)):
            return i + 1
    return min(len(left), len(right)) + 1 if len(left) != len(right) else None


def registry_disagreements(checks: list[dict]) -> tuple[list[str], int | None]:
    """Compare supplied facts across registries even when the local citation is sparse."""
    fields = []
    years = [set(c["publication_years"]) for c in checks if c.get("publication_years")]
    if years and not set.intersection(*years):
        fields.append("year")
    named = [c for c in checks if c.get("remote_authors")]
    for a, b in combinations(named, 2):
        if position := _byline_difference(a, b):
            fields.append("authors")
            return fields, position
    return fields, None
