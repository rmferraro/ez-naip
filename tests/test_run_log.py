from ez_naip.run_log import RunLog


def test_reusing_log_path_appends_run_markers(tmp_path):
    log_path = tmp_path / "download.log"

    with RunLog(log_path) as run_log:
        run_log.info("message=first")
    with RunLog(log_path) as run_log:
        run_log.info("message=second")

    logged = log_path.read_text()
    assert "message=first" in logged
    assert "message=second" in logged
    assert logged.count("run status=started") == 2
    assert logged.count("run status=complete") == 2
