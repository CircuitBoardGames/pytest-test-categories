"""deepsec: the CI log shows this job's own processes by name, not every process on the host.

The runner is a host executor on a machine other users work on, and a job's log can be read by the
author of the PR that ran it. The step that looks for processes a test left behind ran
`ps -eo ...,args`, which printed the full command line of every process of every user into that log,
and command lines carry paths, hosts and sometimes secrets. A leftover of the suite runs as the
job's own user, so that user's processes are the whole subject, and a name says what was left.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = next(p for p in Path(__file__).resolve().parents if (p / ".forgejo" / "workflows").is_dir())
WORKFLOWS = sorted((ROOT / ".forgejo" / "workflows").glob("*.yml"))
OWN = '-u "$(id -u)"'
pytestmark = pytest.mark.medium  # it runs `ps`


def ps_calls(text):
    """Each `ps ...` invocation in a workflow's run: scripts, up to its pipe or line end."""
    calls = []
    for job in yaml.safe_load(text)["jobs"].values():
        for step in job.get("steps") or []:
            script = "\n".join(l for l in str(step.get("run", "")).splitlines() if not l.lstrip().startswith("#"))
            calls += re.findall(r"(?<![\w.-])ps(?: [^|;&\n]*)?", script)  # a comment line runs nothing
    return [c.strip() for c in calls]


def wide(call):
    """Why a `ps` call shows more than the caller's own processes by name, or None."""
    if OWN not in call:
        return "not limited to the job's own user"
    args = call.replace(OWN, "").split()[1:]
    if any(re.fullmatch(r"-[A-Za-z]*[eAa][A-Za-z]*", a) or a in ("aux", "ax", "auxww", "-ef") for a in args):
        return "selects every process"
    if re.search(r"\b(args|cmd|command)\b", call):
        return "prints command lines"
    return None


def test_the_corpus_has_the_step__control():
    calls = [c for p in WORKFLOWS for c in ps_calls(p.read_text())]
    assert calls, "no ps call found: the survivors step is the subject, and it is gone or renamed"


def test_no_workflow_lists_other_users_processes_or_any_command_line():
    # One test over every workflow, not one per file: a file with no `ps` call passes with or without the fix.
    assert [(p.name, c, wide(c)) for p in WORKFLOWS for c in ps_calls(p.read_text()) if wide(c)] == []


def test_the_listing_it_runs_holds_only_this_users_processes():
    """Run the call itself: every pid it prints belongs to whoever ran it."""
    (call,) = {c for p in WORKFLOWS for c in ps_calls(p.read_text())}
    out = subprocess.run(["sh", "-c", call], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    rows = out.stdout.splitlines()
    assert rows[0].split()[:2] == ["PID", "PPID"] and len(rows) > 1
    assert len(rows[0].split()) == 5, "pid, ppid, age, state and a name: no column for arguments"
    owners = set()
    for row in rows[1:]:
        try:
            owners.add(os.stat(f"/proc/{row.split()[0]}").st_uid)
        except FileNotFoundError:
            pass  # it ended between the listing and this read
    assert owners == {os.getuid()}


@pytest.mark.parametrize("call, why", [
    ("ps -eo pid,ppid,etimes,stat,args --sort=etimes", "not limited to the job's own user"),
    ("ps aux", "not limited to the job's own user"),
    (f"ps -e {OWN} -o pid,comm", "selects every process"),
    (f"ps {OWN} -o pid,args", "prints command lines"),
    (f"ps {OWN} -o pid,cmd", "prints command lines"),
    (f"ps {OWN} -o pid,command", "prints command lines"),
])
def test_the_check_names_a_wide_listing__control(call, why):
    assert wide(call) == why


def test_the_check_finds_a_call_and_passes_a_narrow_one__control():
    doc = (f"on:\n  pull_request:\njobs:\n  t:\n    steps:\n      - run: |\n          echo a\n"
           f"          # ps -e is what this replaced\n          ps {OWN} -o pid,comm | head\n")
    assert ps_calls(doc) == [f"ps {OWN} -o pid,comm"]
    assert wide(ps_calls(doc)[0]) is None
