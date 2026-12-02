"""Open bugs in privacy/labels.py, privacy/policy.py and privacy/translog.py (strict xfail)."""
import pytest
from hera.privacy import translog
from hera.privacy.policy import load_policy
from hera.types import RepoClass


def _write(tmp_path, text):
    p = tmp_path / "policy.toml"
    p.write_text(text, encoding="utf-8")
    return p


@pytest.mark.xfail(strict=True, reason="OPEN BUG LABELS-1: a duplicate [[repo]] id silently "
                   "overrides an earlier stricter class (sensitive -> public)")
def test_duplicate_repo_id_does_not_downgrade_class(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    text = (f'[[repo]]\nid = "r"\npath = "{repo.as_posix()}"\nclass = "sensitive"\n'
            f'[[repo]]\nid = "r"\npath = "{repo.as_posix()}"\nclass = "public"\n')
    try:
        pol = load_policy(_write(tmp_path, text))
    except ValueError:
        return                       # rejecting the duplicate is fine too
    assert pol.repo_class("r") is RepoClass.SENSITIVE


@pytest.mark.xfail(strict=True, reason="OPEN BUG LABELS-2: a relative repo path in policy.toml "
                   "is resolved against the process cwd, so the classified folder moves with cwd")
def test_relative_repo_path_does_not_depend_on_cwd(tmp_path, monkeypatch):
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    p = policy_dir / "policy.toml"
    p.write_text('[[repo]]\nid = "r"\npath = "code"\nclass = "public"\n', encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    try:
        pol = load_policy(p)
    except ValueError:
        return                       # rejecting a relative path is fine too
    # Whatever the anchor, it must not be the caller's working directory.
    assert pol.repo_for_path(elsewhere / "code" / "f.py") is None


@pytest.mark.xfail(strict=True, reason="OPEN BUG LABELS-3: malformed policy.toml entries raise "
                   "KeyError/TypeError instead of ValueError like an unknown class")
@pytest.mark.parametrize("text", [
    '[[repo]]\nid = "r"\nclass = "public"\n',              # no path
    '[[repo]]\nid = "r"\npath = "/x"\n',                    # no class
    '[repo]\nid = "r"\npath = "/x"\nclass = "public"\n',    # table, not array of tables
    'repo = "x"\n',
])
def test_malformed_policy_raises_value_error(tmp_path, text):
    with pytest.raises(ValueError):
        load_policy(_write(tmp_path, text))


@pytest.mark.xfail(strict=True, reason="OPEN BUG LABELS-4: translog.verify crashes with TypeError "
                   "on a tampered row holding a BLOB instead of reporting the chain broken")
def test_verify_reports_blob_tamper_instead_of_crashing(conn):
    translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"x", at=1.0)
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                "AND tbl_name='transmissions'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("UPDATE transmissions SET reason=? WHERE seq=1", (b"\x00edited",))
    assert translog.verify(conn) == (False, 1)
