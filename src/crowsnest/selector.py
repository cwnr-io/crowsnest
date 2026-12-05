"""Kubernetes-style label selectors, used to pick clusters by their config labels.

    region=EMEA                      equality ('==' works too)
    environment!=dev                 inequality (also true when the label is absent)
    environment in (prod,staging)    set membership
    kind notin (kind,k3s)            set exclusion (also true when absent)
    tier / !tier                     label exists / does not exist

Requirements separated by commas are ANDed:  region=EMEA,environment=prod
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

_KEY = r"[A-Za-z0-9][-A-Za-z0-9_./]*"
_VALUE = r"[-A-Za-z0-9_.]*"
_REQUIREMENT = re.compile(
    rf"""^\s*(?:
        (?P<not>!)\s*(?P<nkey>{_KEY})                                   # !key
      | (?P<skey>{_KEY})\s+(?P<setop>in|notin)\s*\((?P<values>[^)]*)\)  # key in (a,b)
      | (?P<ekey>{_KEY})\s*(?P<op>==|!=|=)\s*(?P<value>{_VALUE})        # key=value
      | (?P<key>{_KEY})                                                 # key
    )\s*$""",
    re.VERBOSE,
)

Labels = Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Requirement:
    text: str
    test: Callable[[Labels], bool]

    def __call__(self, labels: Labels) -> bool:
        return self.test(labels)


@dataclass(frozen=True, slots=True)
class Selector:
    requirements: tuple[Requirement, ...]

    @classmethod
    def parse(cls, *expressions: str) -> Selector:
        """Parse one or more selector strings; everything is ANDed."""
        reqs = [_parse_requirement(part) for e in expressions for part in _split(e)]
        return cls(tuple(reqs))

    def matches(self, labels: Labels) -> bool:
        return all(r(labels) for r in self.requirements)

    def __bool__(self) -> bool:
        return bool(self.requirements)

    def __str__(self) -> str:
        return ",".join(r.text for r in self.requirements)


def _split(expression: str) -> list[str]:
    """Split on commas that are not inside parentheses."""
    parts, depth, current = [], 0, []
    for ch in expression:
        if ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        depth += {"(": 1, ")": -1}.get(ch, 0)
        current.append(ch)
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def _parse_requirement(text: str) -> Requirement:
    m = _REQUIREMENT.match(text)
    if not m:
        raise ValueError(f"invalid label selector {text!r} (examples: region=EMEA, 'env in (a,b)')")
    if key := m["nkey"]:
        return Requirement(text, lambda labels: key not in labels)
    if key := m["skey"]:
        values = frozenset(v.strip() for v in m["values"].split(",") if v.strip())
        if m["setop"] == "in":
            return Requirement(text, lambda labels: labels.get(key) in values)
        return Requirement(text, lambda labels: labels.get(key) not in values)
    if key := m["ekey"]:
        value = m["value"]
        if m["op"] == "!=":
            return Requirement(text, lambda labels: labels.get(key) != value)
        return Requirement(text, lambda labels: labels.get(key) == value)
    key = m["key"]
    return Requirement(text, lambda labels: key in labels)
