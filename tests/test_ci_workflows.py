"""Dependabot auto-merge needs an event GitHub allows and one status that covers every test job."""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def test_auto_merge_does_not_use_the_event_github_blocks():
    text = (WORKFLOWS / "dependabot-auto-merge.yaml").read_text(encoding="utf-8")
    assert re.search(r"^on: pull_request$", text, re.MULTILINE)
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in text


def test_the_required_check_needs_every_other_job():
    text = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")
    jobs = re.findall(r"^  ([\w-]+):$", text.split("\njobs:\n", 1)[1], re.MULTILINE)
    assert jobs[-1] == "required-checks"
    required = text.split("\n  required-checks:\n", 1)[1]
    assert "name: Required checks\n" in required  # the name branch protection requires
    assert (
        "if: always()\n" in required
    )  # a skipped required check would count as passed
    needs = re.search(r"needs: \[(.*)\]", required).group(1).split(", ")
    assert sorted(needs) == sorted(jobs[:-1])
