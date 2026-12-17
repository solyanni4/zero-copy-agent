import os
import pytest
from pathlib import Path


@pytest.fixture(autouse=True, scope="session")
def isolate_zca_data_dir(tmp_path_factory):
    """Redirects ZCA_DATA_DIR to a temporary directory during pytest so production ~/.zero-copy-agent is never touched."""
    prev = os.environ.get("ZCA_DATA_DIR")
    sandbox = tmp_path_factory.mktemp("zca_test_data")
    os.environ["ZCA_DATA_DIR"] = str(sandbox)
    try:
        yield sandbox
    finally:
        if prev is None:
            os.environ.pop("ZCA_DATA_DIR", None)
        else:
            os.environ["ZCA_DATA_DIR"] = prev


@pytest.fixture(autouse=True, scope="session")
def protect_repo_configs():
    """Guarantees that test execution does not leave modified config files in the working tree."""
    subscriptions_path = Path("subscriptions.yaml")
    config_path = Path("config.yaml")

    sub_bytes = subscriptions_path.read_bytes() if subscriptions_path.exists() else None
    cfg_bytes = config_path.read_bytes() if config_path.exists() else None

    yield

    if sub_bytes is not None and subscriptions_path.exists():
        subscriptions_path.write_bytes(sub_bytes)
    if cfg_bytes is not None and config_path.exists():
        config_path.write_bytes(cfg_bytes)


@pytest.fixture(autouse=True, scope="session")
def disable_tab_human_cooldown_by_default():
    """Disables the 12-25s human-rhythm tab cooldown during pytest runs (explicitly tested in test_v13_part_a.py)."""
    prev_min = os.environ.get("ZCA_TAB_COOLDOWN_MIN_SEC")
    prev_max = os.environ.get("ZCA_TAB_COOLDOWN_MAX_SEC")
    os.environ["ZCA_TAB_COOLDOWN_MIN_SEC"] = "0"
    os.environ["ZCA_TAB_COOLDOWN_MAX_SEC"] = "0"
    yield
    if prev_min is None:
        os.environ.pop("ZCA_TAB_COOLDOWN_MIN_SEC", None)
    else:
        os.environ["ZCA_TAB_COOLDOWN_MIN_SEC"] = prev_min
    if prev_max is None:
        os.environ.pop("ZCA_TAB_COOLDOWN_MAX_SEC", None)
    else:
        os.environ["ZCA_TAB_COOLDOWN_MAX_SEC"] = prev_max
