"""Import first: points BillOps at a throwaway database and keys."""
import atexit
import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="billops-eval-")
os.environ["DATABASE_URL"] = os.environ.get("EVAL_DATABASE_URL") or f"sqlite:///{_tmp}/eval.db".replace("\\", "/")
os.environ["SECRETS_DIR"] = _tmp
os.environ.setdefault("REVIEW_SAMPLE_RATE", "0")

from billops import seed  # noqa: E402
from billops.a2a_client import AgentClient  # noqa: E402
from billops.db import Incident, new_id, session  # noqa: E402
from billops.graph import Orchestrator, checkpointer  # noqa: E402

credentials = {name: (pw, secret) for name, _, pw, secret in seed.init(reset_users=True)}
_cp = checkpointer()
orch = Orchestrator(AgentClient(in_process=True), _cp.__enter__())


def submit(title: str, description: str, variant: str = "A", by: str = "asha") -> tuple[Incident, dict]:
    """Run one ticket through the real graph and the real A2A protocol, in process."""
    iid = new_id("INC")
    with session() as s:
        s.add(Incident(id=iid, title=title, description=description, created_by=by, variant=variant))
    state = orch.start(iid, title, description, variant)
    with session() as s:
        return s.get(Incident, iid), state


@atexit.register
def _close():
    orch.c.close()
    _cp.__exit__(None, None, None)
