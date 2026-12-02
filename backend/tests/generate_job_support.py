"""Run a baseline generate the way production does, inside a test.

Since 2026-12-02 the generate routes queue a job and return 202; the worker
runs it (app/generate_jobs.py). A test posts, then runs the worker's own
`run_next` in-process:

- on the test's connection, so it sees the test's unflushed-then-flushed
  rows and its writes roll back with the test;
- as `wingrc_app`, the role the worker connects as on live, with **no org
  set**, as the worker has none. A job body that read an org-scoped table
  would raise WR001 here as it would there (tests/test_generate_jobs.py
  holds that);
- with the advisory lock on a connection of its own, as in production.

Storage is one InMemoryStorageClient for the whole test, so what the route
stored is what the worker reads.
"""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app import generate_jobs
from app.main import app
from app.storage import StorageClient, get_storage_client


class SharedStorage(StorageClient):
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def upload_file(self, key: str, data: bytes, content_type: str) -> None:
        self.files[key] = data

    def presigned_url(self, key, expires_in=300, download_filename=None) -> str:
        return f"http://fake-storage/{key}"

    def delete_file(self, key: str) -> None:
        self.files.pop(key, None)

    def get_bytes(self, key: str) -> bytes:
        return self.files.get(key, b"")


def use_shared_storage(storage: StorageClient | None = None) -> StorageClient:
    """Every request after this in the test gets the same storage."""
    storage = storage or SharedStorage()
    app.dependency_overrides[get_storage_client] = lambda: storage
    return storage


@contextmanager
def as_the_worker(db_session: Session):
    """generate_jobs' sessions on the test connection, as wingrc_app, no org."""
    db_session.flush()
    conn = db_session.connection()
    url = conn.engine.url

    def _sessions() -> Session:
        return Session(
            conn, join_transaction_mode="create_savepoint", expire_on_commit=False, autoflush=False
        )

    conn.execute(text("RESET app.current_org"))
    conn.execute(text("SET ROLE wingrc_app"))
    try:
        with (
            patch.object(generate_jobs, "SessionLocal", _sessions),
            patch.object(
                generate_jobs, "_lock_engine", lambda: create_engine(url, poolclass=NullPool)
            ),
        ):
            yield
    finally:
        conn.execute(text("RESET ROLE"))
        db_session.expire_all()


def run_worker(db_session: Session, storage: StorageClient, provider_factory=None) -> list[dict]:
    """Run every queued generate to its end, as the worker would."""
    from app.routers import admin_products

    # The route's provider: a test patches admin_products.get_ai_provider,
    # and the worker must call the same one.
    factory = provider_factory or (lambda session: admin_products.get_ai_provider(session))
    outcomes = []
    with as_the_worker(db_session):
        while (outcome := generate_jobs.run_next(storage, provider_factory=factory)) is not None:
            outcomes.append(outcome)
    return outcomes


class Generated:
    """What a test reads after a generate: the 202 (or the refusal), the
    job as the screen reads it, and its result."""

    def __init__(self, post, job: dict | None) -> None:
        self.post = post
        self.job = job

    @property
    def status_code(self) -> int:
        """The post's own status when it was refused; 200 when the job
        succeeded; otherwise the job's status and error, as a string, so a
        test cannot mistake a failed job for a refusal, and a failure says
        why."""
        if self.post.status_code != 202:
            return self.post.status_code
        if self.job["status"] == "succeeded":
            return 200
        return f"{self.job['status']}: {self.job['error']}"

    def json(self) -> dict:
        if self.post.status_code != 202:
            return self.post.json()
        return self.job["result"] if self.job["status"] == "succeeded" else self.job


def generate(client, db_session, path: str, *, storage: StorageClient | None = None, **post):
    """Post a generate, run the worker, and read the job back."""
    storage = storage or use_shared_storage()
    r = client.post(path, **post)
    if r.status_code != 202:
        return Generated(r, None)
    run_worker(db_session, storage)
    job = client.get(f"/admin/products/generate-jobs/{r.json()['id']}").json()
    return Generated(r, job)
