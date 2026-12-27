import os

os.environ["LLM_PROVIDER"] = "offline"  # tests never spend money, whatever .env says

from evals import env  # noqa: E402,F401  points everything at a throwaway database

import pytest  # noqa: E402

from billops import seed  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_billing():
    seed.reset_billing()
