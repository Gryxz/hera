"""Hugging Face and GitLab tokens are found even without an assignment label (bug 54)."""
import pytest
from hera.privacy.scanners.secrets import scan_secrets

# Invented values, assembled at runtime so no key-shaped literal sits in the repository.
HF = "hf_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZaBcDeFgH"
GLPAT = "glpat-" + "aB3dE5fG7hI9jK1lM3nO"


@pytest.mark.parametrize("text,name", [
    (f"HF_TOKEN_VALUE {HF}", "huggingface_token"),
    (f"HUGGINGFACEHUB_API = {HF}", "huggingface_token"),
    (f"curl -H 'Authorization: Bearer {HF}'", "huggingface_token"),
    (GLPAT, "gitlab_token"),
    (f"remote https://oauth2:{GLPAT}@gitlab.example/x.git", "gitlab_token"),
])
def test_prefixed_tokens_found(text, name):
    assert f"secret:{name}" in scan_secrets(text.encode())


@pytest.mark.parametrize("text", [
    "--model /models/hf_cache_copy",
    "from transformers import hf_hub_download",
    "hf_" + "short",
    "glpat-" + "short",
    "use the hf_hub_download_and_cache_all_models_now helper",
])
def test_lookalikes_not_flagged(text):
    assert scan_secrets(text.encode()) == []
