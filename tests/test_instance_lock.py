import subprocess
import sys

from app.instance_lock import InstanceLock


def test_second_process_cannot_share_account_database(tmp_path):
    path = tmp_path / "instance.lock"
    lock = InstanceLock(path).acquire()
    command = [sys.executable, "-c", "from pathlib import Path; from app.instance_lock import InstanceLock; import sys; InstanceLock(Path(sys.argv[1])).acquire()", str(path)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=3)
        assert result.returncode != 0
        assert "Run exactly one server worker" in result.stderr
    finally:
        lock.release()
    assert subprocess.run(command, capture_output=True, timeout=3).returncode == 0
