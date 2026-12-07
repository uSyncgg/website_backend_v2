def test_ci_reports_failures() -> None:
    raise AssertionError("Deliberate: shows the pytest check fails")
