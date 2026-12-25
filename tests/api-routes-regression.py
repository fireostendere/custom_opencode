#!/usr/bin/env python3
"""Every /api path our code calls must be a route of the pinned OpenCode V2.

Browser and server tests use fixture backends, which happily answer a route the
real engine no longer has: approvals, question cancel and the file viewer once
stayed broken behind green CI. Methods are not checked, only paths.
"""
from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
ROUTES = {
    line
    for line in (ROOT / "tests/fixtures/opencode-v2-routes.txt").read_text().splitlines()
    if line and not line.startswith("#")
}
NOT_OPENCODE = {"/api/chat", "/api/generate", "/api/version"}  # Ollama
PLUGIN_RPC = re.compile(r"/api/rpc/[\w.-]+/[\w.-]+")  # /api/rpc/<plugin>/<method>, ours


def paths(source: str) -> set[str]:
    """/api paths in string literals, with ${...} and {...} segments as :p."""
    found = set()
    for match in re.finditer(r"/api/", source):
        index, path = match.end(), "/api/"
        while index < len(source):
            char = source[index]
            if char in "${":
                if not path.endswith("/"):
                    break  # `/api/model${query}`: the path ends here
                index, depth = source.index("{", index) + 1, 1
                while depth:
                    depth += {"{": 1, "}": -1}.get(source[index], 0)
                    index += 1
                path += ":p"
            elif re.match(r"[\w.:-]|/", char):
                path += char
                index += 1
            else:
                break
        found.add(re.sub(r":\w+", ":p", path.rstrip(".:")))
    return {path for path in found if not path.endswith("/")}  # a trailing slash is a prefix test


assert paths("`/api/session/${id({a:1})}/form/${f}?x=1` '/api/model${q}' f\"/api/session/{sid}/x\" '/api/fs/'") == {
    "/api/session/:p/form/:p", "/api/model", "/api/session/:p/x",
}

unknown = []
for pattern in ("app/*.py", "app/web/*.js", "scripts/*.py", "config/plugins/**/*.js*"):
    for file in sorted(ROOT.glob(pattern)):
        if "vendor" in file.parts:
            continue
        for path in sorted(paths(file.read_text(encoding="utf-8"))):
            if path not in ROUTES | NOT_OPENCODE and not PLUGIN_RPC.fullmatch(path):
                unknown.append(f"{file.relative_to(ROOT)}: {path}")
assert not unknown, "paths the pinned OpenCode does not serve:\n" + "\n".join(unknown)
print("API route regression passed: every /api path exists in the pinned OpenCode")
