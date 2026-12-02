import pytest

from hera import modelpolicy as M


@pytest.mark.xfail(strict=True, reason="OPEN BUG DECIDE-1: python --check-hash-based-pycs VALUE hides a known runtime "
                   "from check_command (repo id loaded unchecked, no offline env, no hatch warning)")
def test_python_value_option_hides_vllm_runtime():
    argv = ["python3", "--check-hash-based-pycs", "default", "-mvllm.entrypoints.cli.main", "serve", "Qwen/Qwen2"]
    # without the interpreter option the same command is refused (repo id); with it nothing is checked
    with pytest.raises(M.ModelRefused):
        M.check_command(["python3", "-mvllm.entrypoints.cli.main", "serve", "Qwen/Qwen2"], verify=False)
    assert M.raw_runtime(argv) == "vllm"
    with pytest.raises(M.ModelRefused):
        M.check_command(argv, verify=False)


@pytest.mark.xfail(strict=True, reason="OPEN BUG DECIDE-2: load_lock lets RecursionError escape for a deeply nested "
                   "models.lock instead of ModelRefused")
def test_load_lock_deep_nesting_is_model_refused(tmp_path):
    lock = tmp_path / "models.lock"
    lock.write_text("[" * 100_000 + "]" * 100_000)
    with pytest.raises(M.ModelRefused):
        M.load_lock(lock)
