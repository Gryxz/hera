"""An end-to-end HERA workflow using only an invented repository and loopback provider."""
import json
import re

import pytest

from hera import cli, sandbox
from test_cli_run import CORRECT_CALC, OBJECTIVE, WRONG_CALC, attempt, hash_of, world  # noqa: F401
from toyrepo import toy_summary_toml


@pytest.mark.skipif(sandbox.detect_mechanism() == "none", reason="Dot's workflow requires a real sandbox")
@pytest.mark.parametrize(("candidate", "expected"), [(CORRECT_CALC, "PASSED"), (WRONG_CALC, "FAILED")],
                         ids=["accepts-correct-change", "rejects-incorrect-change"])
def test_dot_workflow(world, capsys, candidate, expected):
    task = "dot-example"
    provider, = world.configure(default=attempt(candidate))
    summary_path = world.specdir / "summary.toml"
    summary_path.write_text(toy_summary_toml(task), encoding="utf-8")
    assert cli.main(["summary", "import", str(summary_path)]) == 0
    match = re.search(r"summary hash: ([0-9a-f]{64})", capsys.readouterr().out)
    assert match is not None
    summary = match.group(1)
    freeze = ["checks", "freeze", "--task", task, "--repo", str(world.toy.source),
              "--spec", str(world.specdir / "spec.toml"), "--summary", summary]
    assert cli.main(freeze) == 2
    assert provider.requests == []
    assert cli.main(["summary", "approve", summary, "--by", "human:rehearsal",
                     "--may-leave-machine", "no"]) == 0
    capsys.readouterr()
    assert cli.main(freeze) == 0
    checkset = hash_of(capsys.readouterr().out)
    args = ["run", "--task", task, "--checkset", checkset, "--objective", OBJECTIVE,
            "--arm", "bare"]
    code = 0 if expected == "PASSED" else 3
    assert cli.main(args) == code
    outcome = capsys.readouterr().out
    assert f"status: {expected}" in outcome
    assert "attempts: 1" in outcome
    assert len(provider.requests) == 2
    assert cli.main(["task", "status", task]) == 0
    assert capsys.readouterr().out.rstrip().endswith(f"status: {expected}")
    assert cli.main(["report", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["summary"]
    assert report["by_arm"]["bare"]["attempts"] == 1
    assert report["verdicts"]["counts"] == {"PASS" if expected == "PASSED" else "FAIL": 1}
    assert report["verdicts_without_sandbox"]["num"] == 0
    assert report["verdicts_without_sandbox"]["den"] == 1
