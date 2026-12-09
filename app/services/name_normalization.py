"""Company and title keys used before an email is linked to an application.

``normalize_label`` only case-folds and strips punctuation. That leaves
``Acme, Inc.`` and ``Acme``, or ``Sr.`` and ``Senior``, as different jobs.
These helpers add legal-suffix stripping, a few employer aliases, title
abbreviations, and an optional seniority strip. The stored name is never
rewritten.
"""

from __future__ import annotations

from app.services.job_finder import normalize_label

# Trailing tokens that are not part of the employer. Matched as whole tokens
# so "Costco" and "Incubator" stay intact.
_LEGAL_SUFFIXES = frozenset({"inc", "incorporated", "llc", "corp", "corporation", "co"})

# ATS and recruiting vendors are not the employer. A company that normalizes
# to one of these is treated as missing.
ATS_VENDORS = frozenset(
    {
        "workday",
        "myworkday",
        "greenhouse",
        "lever",
        "icims",
        "ashby",
        "smartrecruiters",
        "taleo",
        "jobvite",
        "bamboohr",
        "recruitee",
        "rippling",
        "ukg",
        "successfactors",
        "brassring",
        "eightfold",
        "phenom",
    }
)

# After suffix stripping. Keys and values are already label-normalized.
_COMPANY_ALIASES = {
    "meta platforms": "meta",
    "facebook": "meta",
    "international business machines": "ibm",
    "jp morgan": "jpmorgan",
    "j p morgan": "jpmorgan",
    "jp morgan chase": "jpmorgan",
    "j p morgan chase": "jpmorgan",
    "jpmorgan chase": "jpmorgan",
    "amazon com": "amazon",
    "hewlett packard enterprise": "hpe",
    "hewlett packard": "hp",
}

_TITLE_ABBREVIATIONS = {
    "sr": "senior",
    "snr": "senior",
    "jr": "junior",
    "jnr": "junior",
    "swe": "software engineer",
    "sde": "software engineer",
    "eng": "engineer",
    "mgr": "manager",
    "dev": "developer",
}

# Dropped only by the loose title key, so "Senior Engineer" can match the
# only "Engineer" row without collapsing two saved rows that both exist.
_SENIORITY = frozenset(
    {
        "senior",
        "junior",
        "staff",
        "principal",
        "lead",
        "associate",
        "intern",
        "internship",
        "entry",
        "mid",
        "level",
        "i",
        "ii",
        "iii",
        "iv",
        "v",
        "l1",
        "l2",
        "l3",
        "l4",
        "l5",
        "l6",
        "l7",
    }
)

_MISSING_COMPANY = frozenset({"", "unknown", "unknown company", "n a", "na", "none", "tbd"})


def normalize_company(value: str | None) -> str:
    """Employer key: punctuation, legal suffixes, aliases, and ATS names."""
    label = normalize_label(value)
    if not label:
        return ""
    tokens = label.split()
    if tokens and tokens[0] == "the" and len(tokens) > 1:
        tokens = tokens[1:]
    if len(tokens) >= 2 and tokens[-2] == "via" and tokens[-1] in ATS_VENDORS:
        tokens = tokens[:-2]
    while tokens and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    key = " ".join(tokens)
    key = _COMPANY_ALIASES.get(key, key)
    if key in ATS_VENDORS:
        return ""
    return key


def company_is_missing(value: str | None) -> bool:
    """True when the text does not name an employer."""
    if normalize_company(value) in _MISSING_COMPANY:
        return True
    return False


def normalize_title(value: str | None, *, loose: bool = False) -> str:
    """Title key. ``loose`` also drops seniority, level words, and lone digits."""
    label = normalize_label(value)
    if not label:
        return ""
    expanded: list[str] = []
    for token in label.split():
        replacement = _TITLE_ABBREVIATIONS.get(token)
        if replacement:
            expanded.extend(replacement.split())
        else:
            expanded.append(token)
    if loose:
        expanded = [token for token in expanded if token not in _SENIORITY and not token.isdigit()]
    return " ".join(expanded)
