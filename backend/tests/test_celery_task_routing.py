from app.celery_app import celery_app


def test_drift_tasks_use_dedicated_queue():
    routes = celery_app.conf.task_routes

    assert routes["app.tasks.drift_detection_task"]["queue"] == "drift"
    assert routes["app.tasks.run_nightly_drift_sweep_task"]["queue"] == "drift"
