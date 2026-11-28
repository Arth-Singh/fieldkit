import tomllib
from pathlib import Path

import fieldkit


def test_the_package_version_is_the_one_of_the_project_file() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert fieldkit.__version__ == project["project"]["version"]
