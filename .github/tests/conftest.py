"""Make the profile refresh script importable and point it at a scratch copy of the repo."""
import importlib
import os
import sys
import urllib.request

import pytest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

README_TEMPLATE = """# Profile

<!-- AUTO:ACTIVITY:START -->
old activity
<!-- AUTO:ACTIVITY:END -->

<!-- AUTO:RELEASES:START -->
old releases
<!-- AUTO:RELEASES:END -->
"""


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Every test runs offline: a real network call fails the test."""

    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted in a test")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


@pytest.fixture
def rp(tmp_path, monkeypatch):
    """The refresh_profile module, writing into tmp_path instead of the real repo."""
    for name in ("GITHUB_TOKEN", "PAGESPEED_API_KEY", "FORCE_PAGESPEED", "FIXTURE", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    module = importlib.import_module("refresh_profile")
    auto = tmp_path / "assets" / "auto"
    readme = tmp_path / "README.md"
    readme.write_text(README_TEMPLATE, encoding="utf-8")
    monkeypatch.setattr(module, "ROOT", str(tmp_path))
    monkeypatch.setattr(module, "AUTO", str(auto))
    monkeypatch.setattr(module, "README", str(readme))
    monkeypatch.setattr(module, "STATE", str(auto / "state.json"))
    monkeypatch.setattr(module, "TOKEN", "")
    monkeypatch.setattr(module, "PSI_KEY", "")
    return module
