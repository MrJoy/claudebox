"""Fail the image build unless claudebox.patch.yml still does what it says.

dsh only warns about a patch entry whose id it does not know (`patch: entry
"X" not found`) and starts anyway, so a dsh upgrade that renamed a plugin would
turn part of the hardening off without a word. This composes the headless
profile with the patch, the way a pass does, and checks that every id the patch
disables exists and comes out disabled, and that every `config:` value it sets
comes out set.

  python3 check_patch.py PATCH

Run by the Dockerfile as root against a throwaway DSH_HOME. Standard library
only: the patch is read with a line parser, which is why claudebox.patch.yml
keeps to `- id:` / `disabled: true` pairs and one-level `config:` blocks. dsh
does not reject a config key it does not know, so the check catches an id that
is gone but only a live pass shows a renamed key.
"""

import os
import subprocess
import sys
import tempfile
from typing import Dict, List


def disabled_ids(patch_text: str) -> List[str]:
    ids: List[str] = []
    current = None
    for raw in patch_text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if line.startswith("- id: "):
            current = line[len("- id: "):].strip()
        elif line.strip() == "disabled: true" and current:
            ids.append(current)
            current = None
    return ids


def config_values(text: str) -> Dict[str, List[str]]:
    """id -> the `key: value` lines of its one-level config block.

    Reads the patch and a --dump-config tree alike.
    """
    out: Dict[str, List[str]] = {}
    current, inside = None, False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if line.startswith("- id: "):
            current, inside = line[len("- id: "):].strip(), False
        elif line == "  config:":
            inside = True
        elif inside and current and line.startswith("    ") and line[4] != " ":
            out.setdefault(current, []).append(line.strip())
        elif line and not line.startswith("    "):
            inside = False
    return out


def composed_state(dump: str) -> Dict[str, bool]:
    """id -> disabled, for every top-level entry in a --dump-config tree."""
    state: Dict[str, bool] = {}
    current = None
    for line in dump.splitlines():
        if line.startswith("- id: "):
            current = line[len("- id: "):].strip()
            state[current] = False
        elif current and line.startswith("  disabled: "):
            state[current] = line.strip() == "disabled: true"
    return state


def main(argv: List[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: check_patch.py PATCH\n")
        return 2
    patch = argv[0]
    with open(patch, encoding="utf-8") as fh:
        text = fh.read()
    wanted, wanted_config = disabled_ids(text), config_values(text)
    if not wanted:
        sys.stderr.write(f"check_patch: {patch} disables nothing\n")
        return 1
    with tempfile.TemporaryDirectory() as home:
        proc = subprocess.run(
            ["dsh", "--profile", "headless", "--patch", patch, "--dump-config"],
            capture_output=True, text=True, env=dict(os.environ, DSH_HOME=home),
            stdin=subprocess.DEVNULL, timeout=300,
        )
    problems = [ln for ln in proc.stderr.splitlines() if "not found" in ln]
    if proc.returncode != 0:
        problems.append(f"dsh --dump-config exited {proc.returncode}: {proc.stderr.strip()[-400:]}")
    state = composed_state(proc.stdout)
    for entry in wanted:
        if entry not in state:
            problems.append(f"{entry}: no such entry in the headless profile")
        elif not state[entry]:
            problems.append(f"{entry}: still enabled after the patch")
    composed_config = config_values(proc.stdout)
    for entry, lines in wanted_config.items():
        for line in lines:
            if line not in composed_config.get(entry, []):
                problems.append(f"{entry}: config `{line}` did not take")
    if problems:
        sys.stderr.write("check_patch: the dsh hardening patch no longer holds:\n")
        for p in problems:
            sys.stderr.write(f"  {p}\n")
        return 1
    print(f"check_patch: {len(wanted)} dsh plugins disabled as intended.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
