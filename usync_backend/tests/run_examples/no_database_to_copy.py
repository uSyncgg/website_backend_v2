import pytest
from xdist.workermanage import WorkerController


# Last, so it replaces the name that conftest.py gives each worker.
@pytest.hookimpl(trylast=True)
def pytest_configure_node(node: WorkerController) -> None:
    node.workerinput["built_database"] = "usync_test_missing"
