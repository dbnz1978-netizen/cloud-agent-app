from app.cloud_agent.resources import calculate_auto_worker_limit


def test_auto_worker_limit_is_bounded_by_cpu_and_memory():
    assert calculate_auto_worker_limit(cpu_count=8, available_bytes=16 * 1024**3) == 4
    assert calculate_auto_worker_limit(cpu_count=2, available_bytes=64 * 1024**3) == 1
    assert calculate_auto_worker_limit(cpu_count=32, available_bytes=1024**3) == 1
    assert calculate_auto_worker_limit(cpu_count=64, available_bytes=128 * 1024**3) == 8


def test_auto_worker_limit_handles_missing_or_invalid_resource_values():
    assert calculate_auto_worker_limit(cpu_count=1, available_bytes=0) == 1
    assert calculate_auto_worker_limit(cpu_count=0, available_bytes=-1) == 1
    assert calculate_auto_worker_limit(cpu_count="bad", available_bytes="bad") == 1
