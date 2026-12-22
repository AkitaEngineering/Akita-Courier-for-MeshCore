import pytest

import akita_courier_meshcore as courier


@pytest.fixture(autouse=True)
def isolated_default_config(tmp_path, monkeypatch):
    """Keep tests from reading or rewriting a developer's local config file."""
    monkeypatch.setattr(
        courier, "CONFIG_FILE", str(tmp_path / "akita_courier_meshcore_config.json"))
