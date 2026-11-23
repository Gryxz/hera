"""The implementer's first messages follow the task's check adapter (python or node)."""
import pytest

from hera.agent.prompts import SYSTEM_ARTEFACT_ID, SYSTEM_TEXT, initial_messages, system_text
from hera.privacy.labels import LabelStore
from hera.privacy.policy import Policy
from hera.types import RepoClass


def _messages(conn, **kw):
    return initial_messages(task_objective="Add parse_amount.", requirements=[("R-1", "parse_amount works")],
                            visible_check_files={}, repo_file_list=["calc.js"], label_store=LabelStore(conn),
                            policy=Policy(repos={"toy": (None, RepoClass.PUBLIC)}), repo_id="toy", **kw)


def test_node_task_prompt_mentions_node_and_not_python_tooling(conn):
    system = _messages(conn, check_adapter="node")[0]
    text = system.data.decode()
    assert "{node}" in text and "node --test" in text
    for word in ("python", "pytest", "conftest", "sitecustomize", "tox.ini", "setup.cfg"):
        assert word not in text.lower(), word
    assert system.artefact_id != SYSTEM_ARTEFACT_ID


@pytest.mark.parametrize("adapter", [None, "pytest", "mixed", "unknown", ""])
def test_python_unknown_or_mixed_tasks_keep_todays_wording(conn, adapter):
    kw = {} if adapter is None else {"check_adapter": adapter}
    system, user = _messages(conn, **kw)
    assert system.data.decode() == SYSTEM_TEXT == system_text(adapter)
    assert system.artefact_id == SYSTEM_ARTEFACT_ID
    assert "conftest.py" in system.data.decode() and "node" not in system.data.decode().lower()
    assert user.data == _messages(conn)[1].data


def test_node_and_python_prompts_differ_only_in_the_adapter_wording(conn):
    py, nd = system_text("pytest").split("\n"), system_text("node").split("\n")
    assert len(py) == len(nd)
    assert sum(a != b for a, b in zip(py, nd)) == 2          # rule 2 and the tools paragraph
