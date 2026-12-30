"""Internet addresses in changed code (docs/TASKS-V2.md, "Rote Linien").

A host the project's code did not name before is a new data source or a new
place that gets data. Both can be forbidden, and no agent has to admit it for
this to be seen: the worker compares the branch with the commit it started from
(``worker/workspace.new_hosts``). Not seen: a host put together at runtime, and
a new page of a host that is in use already.
"""

from __future__ import annotations

import ipaddress
import re

TEST = re.compile(r"(^|/)(tests?|__tests__|fixtures)/|(^|/)(test_[^/]*|conftest)\.py$|\.(test|spec)\.[a-z]+$", re.I)
DOC = re.compile(r"\.(md|rst|txt)$", re.I)
DATA = re.compile(r"\.json$", re.I)
# Pictures, dumps and logs name hosts nobody talks to.
_NO_CODE = re.compile(r"\.(svg|log|csv|lock)$", re.I)

_COMMENT = re.compile(r"(^|\s)#(?![\w{!]).*$|(^|\s)//(?=\s|$).*$|^\s*(\*|/\*|--\s).*$|<!--.*?(-->|$)|\{#.*?(#\}|$)")
_NAME = r"((?:[a-z0-9_-]+\\?\.)+"      # a dot may be escaped: hosts also stand in patterns
# In front of a domain may stand a placeholder: "https://{s}.tiles.net", f"{land}.shop.de".
_URL = re.compile(rf"(?:https?|wss?|ftp):\\?/\\?/(?:[^\s/@\"']*@)?(?:[^\s/\"']*[}}*]\.)?(?:{_NAME}[a-z]{{2,}})|(\d{{1,3}}(?:\.\d{{1,3}}){{3}}))", re.I)
_BARE = re.compile(rf"(?:(?<![\w@./\\-])|(?<=[}}*\"'`]\.)|(?<=[\"'`(=]//)){_NAME}(?:de|com|net|org|eu|cloud|biz|dk|nl|ch|fr|uk|gov|edu))(?![\w(\[-]|\.\w|\s*=)", re.I)
# Endings that are also names of attributes: only in quotes or before a path.
_QUOTED = re.compile(rf"""(?:(?<=["'`])|(?<=["'`]//)|(?<=[\s(|?])(?=[^\s"']+/)){_NAME}(?:io|app|shop|dev|info|ai|at|me|co|tv|us|schwarz))(?=["'`/])""", re.I)
_NOBODY = re.compile(r"(^|\.)(w3\.org|schema\.org|yaml\.org|example\.(com|org|net|de)|localhost)$|\.(local|internal|example|test|invalid|py|js|html)$")


def code(path: str) -> bool:
    return not (TEST.search(path) or DOC.search(path) or _NO_CODE.search(path))


def without_comment(line: str) -> str:
    return _COMMENT.sub(" ", line)


def _public(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return not _NOBODY.search(host)


def named(line: str) -> set[str]:
    """The hosts one line of code names, "www." left out."""
    if "." not in line:
        return set()
    line = without_comment(line)
    found = {g for rx in (_URL, _BARE, _QUOTED) for m in rx.finditer(line) for g in m.groups() if g}
    return {h for h in (f.replace("\\", "").lower().removeprefix("www.") for f in found) if "." in h and _public(h)}
