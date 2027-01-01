"""What ``docker ps`` prints, for the fakes of these tests."""

from __future__ import annotations

import re
from typing import Iterable


def ps(cmd: list[str], containers: Iterable[tuple[str, str, dict, str]]) -> str:
    """``containers``: (id, name, labels, status). What has ended is listed only with ``-a``."""
    want = [a.removeprefix("label=").split("=", 1) for a in cmd if a.startswith("label=")]
    fmt = cmd[cmd.index("--format") + 1]
    return "\n".join(re.sub(r'\{\{\.Label "([^"]+)"\}\}', lambda m, lb=labels: lb.get(m[1], ""),
                            fmt.replace("{{.ID}}", cid).replace("{{.Names}}", name))
                     for cid, name, labels, status in containers
                     if (status != "exited" or {"-a", "--all"} & set(cmd))
                     and all(labels.get(k) == v[0] if v else k in labels for k, *v in want))
