"""Database-backed task API, preserving the original engine call surface."""
from app.config import DATA_DIR
from app import task_repository as repository


def _path():
    return DATA_DIR / 'engine_tasks.json'


def recover_interrupted():
    repository.import_legacy(_path())
    return repository.recover_interrupted()


def create_task(kind, prompt, **extra):
    task, _ = repository.create(kind, prompt, **extra)
    return task


def update_task(tid, **changes):
    return repository.update(tid, **changes)


get_task = repository.get
list_tasks = repository.list_tasks
count_active = repository.count_active
find_image_request = repository.find_request
discard_unaccepted = repository.discard_unaccepted
claim_task = repository.claim
