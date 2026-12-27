from evals import env  # noqa: F401  points everything at a throwaway database

import pytest

from billops import seed


@pytest.fixture(autouse=True)
def fresh_billing():
    seed.reset_billing()
