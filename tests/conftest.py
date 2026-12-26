from collections.abc import Iterator
from pathlib import Path

import pytest
from support import Servers

# pytest does not make the parents of its `--basetemp`, and a fresh clone has none.
(Path(__file__).parents[1] / ".scratch").mkdir(exist_ok=True)


@pytest.fixture
def servers() -> Iterator[Servers]:
    with Servers() as all_of_them:
        yield all_of_them
