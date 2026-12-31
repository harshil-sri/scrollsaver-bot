"""Tests never see real keys, so a failing assertion can never print one."""
import pytest

from scrollsaver import config, llm


@pytest.fixture(autouse=True)
def no_real_secrets(monkeypatch):
    for name in config.SECRET_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "NOTION_PARENT_PAGE_ID", "parent-page")
    llm._resting.clear()
