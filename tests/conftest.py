import pytest

from radiant.config import Config


@pytest.fixture
def config(tmp_path):
    return Config(root=tmp_path)
