"""The schema moves up and down, and matches the models (agent UI, part 1)."""

import os
import sqlite3
import subprocess
import sys

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

from tests.store_support import (NOW, REPO_ROOT, add_request, add_version,
                                 fresh_database)

from store import db, migrate, repo
from store.errors import StoreError
from store.states import MessageKind, Verdict

TABLES = {"study", "study_version", "member_key", "workflow_version", "decision",
          "request", "run_summary", "dataset_binding", "federation_list",
          "node_status", "outgoing_message", "tes_task", "tes_listener",
          "workspace_dir", "member_token", "acceptance", "task"}


def test_upgrade_creates_every_table(tmp_path):
    _, engine = fresh_database(tmp_path)
    assert TABLES <= set(inspect(engine).get_table_names())
    assert migrate.is_current(engine)


def test_downgrade_removes_them_and_upgrade_returns(tmp_path):
    url, engine = fresh_database(tmp_path)
    migrate.downgrade(url)
    assert not TABLES & set(inspect(engine).get_table_names())
    assert not migrate.is_current(engine)
    migrate.upgrade(url)
    assert TABLES <= set(inspect(engine).get_table_names())


def test_the_migrations_match_the_models(tmp_path):
    """A column added to a model and to no migration fails only in production."""
    _, engine = fresh_database(tmp_path)
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True})
        assert compare_metadata(context, SQLModel.metadata) == []


def test_the_partial_index_survives_migration(tmp_path):
    """compare_metadata does not look at index conditions, so this does."""
    _, engine = fresh_database(tmp_path)
    with engine.connect() as connection:
        sql = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'one_approved_version'"
        ).scalar()
    assert "UNIQUE" in sql and "state = 'approved'" in sql


def test_a_run_keeps_one_live_message_of_a_kind_beside_those_given_up(tmp_path):
    """The message of each attempt is kept (0015), and still one that is not given up."""
    _, engine = fresh_database(tmp_path)
    with engine.connect() as connection:
        sql = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'one_live_message_per_kind'"
        ).scalar()
    assert "UNIQUE" in sql and "abandoned_at IS NULL" in sql
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE")
        first = repo.add_message(session, "run_1", MessageKind.RELEASED_RESULT, b"{}", NOW)
        repo.abandon_message(session, first.id, "task_lease_not_valid", NOW)
        repo.add_message(session, "run_1", MessageKind.RELEASED_RESULT, b"{}", NOW)
    with pytest.raises(IntegrityError):
        with db.writing(engine) as session:
            repo.add_message(session, "run_1", MessageKind.RELEASED_RESULT, b"{}", NOW)


def test_key_not_listed_comes_with_0016_and_goes_with_it(tmp_path):
    """0016: a refusal can name key_not_listed, and going down drops those refusals."""
    url, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        for request_id, code in (("req_1", "key_not_listed"), ("req_2", "bad_signature")):
            add_request(session, request_id)
            repo.set_verdict(session, request_id, Verdict.REFUSED, failed_check=code)
    migrate.downgrade(url, "0015")
    with engine.connect() as connection:
        rows = connection.exec_driver_sql("SELECT request_id FROM request").all()
    assert rows == [("req_2",)]
    with pytest.raises(Exception, match="CHECK"):
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE request SET failed_check = 'key_not_listed'")
    migrate.upgrade(url)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE request SET failed_check = 'key_not_listed'")
    assert migrate.is_current(engine)


def test_the_check_10_codes_come_with_0017_and_turn_back_into_visa_missing(tmp_path):
    """0017: token_invalid and access_revoked; going down, they are visa_missing again."""
    url, engine = fresh_database(tmp_path)
    codes = {"req_1": "token_invalid", "req_2": "access_revoked", "req_3": "expired"}
    with db.writing(engine) as session:
        for request_id, code in codes.items():
            add_request(session, request_id)
            repo.set_verdict(session, request_id, Verdict.REFUSED, failed_check=code)
    migrate.downgrade(url, "0016")
    with engine.connect() as connection:
        rows = dict(connection.exec_driver_sql(
            "SELECT request_id, failed_check FROM request").all())
    assert rows == {"req_1": "visa_missing", "req_2": "visa_missing", "req_3": "expired"}
    for code in ("token_invalid", "access_revoked"):
        with pytest.raises(Exception, match="CHECK"):
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    f"UPDATE request SET failed_check = '{code}' WHERE request_id = 'req_1'")
    migrate.upgrade(url)
    assert migrate.is_current(engine)


def a_run_with_a_notice(engine):
    """Rows that point at each other: a message at its run, the run at its request."""
    with db.writing(engine) as session:
        add_version(session)
        add_request(session, "req_1")
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED, run_id="run_1")
        repo.save_run(session, "run_1", state="COMPLETE", request_id="req_1")
        repo.add_message(session, "run_1", MessageKind.WITHHELD_RESULT, b"{}", NOW)


@pytest.mark.parametrize("revision", ["0015", "0013", "0008"])
def test_a_database_with_runs_migrates_and_keeps_them(tmp_path, revision):
    """Rebuilding a table drops it, which foreign keys refuse while rows point at it."""
    url, engine = fresh_database(tmp_path)
    a_run_with_a_notice(engine)
    migrate.downgrade(url, revision)
    migrate.upgrade(url)
    assert migrate.is_current(engine)
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT request.request_id, run_summary.run_id, outgoing_message.kind "
            "FROM outgoing_message JOIN run_summary USING (run_id) "
            "JOIN request USING (request_id)").all()
        broken = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        enforced = connection.exec_driver_sql("PRAGMA foreign_keys").scalar()
    assert rows == [("req_1", "run_1", "withheld_result")]
    assert broken == [] and enforced == 1


def test_a_migration_that_would_leave_rows_pointing_at_nothing_is_undone(tmp_path):
    url, engine = fresh_database(tmp_path)
    a_run_with_a_notice(engine)
    migrate.downgrade(url, "0015")
    raw = sqlite3.connect(tmp_path / "agent.db")        # foreign keys off, as SQLite's default
    raw.execute("DELETE FROM request")
    raw.commit()
    raw.close()
    with pytest.raises(StoreError, match="run_summary"):
        migrate.upgrade(url)
    assert migrate.current(engine) == "0015"


def test_the_command_line_migrates_the_configured_database(tmp_path):
    url = f"sqlite:///{tmp_path}/cli.db"
    subprocess.run([sys.executable, "-m", "store", "migrate"], cwd=REPO_ROOT,
                   env={**os.environ, "BIOCHEF_DB_URL": url}, check=True)
    engine = db.make_engine(url)
    assert migrate.is_current(engine)


def test_joined_rows_go_and_the_rest_keep_their_verdict(tmp_path):
    """0003: a joined row was a second request_id, which is now a request of its own."""
    url = f"sqlite:///{tmp_path}/old.db"
    migrate.upgrade(url, "0002")
    engine = db.make_engine(url)
    columns = ("request_id, study_id, study_version, study_digest, workflow_digest, "
               "member, node, datasets, not_after, payload_digest, raw, received_at, "
               "verdict, joined_request_id")
    values = ("'{0}', 's', 1, 'd', 'w', 'm', 'n', '[]', '2026-01-01 00:00:00', 'p', "
              "x'00', '2026-01-01 00:00:00', '{1}', {2}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"INSERT INTO request ({columns}) VALUES ({values.format('req_1', 'accepted', 'NULL')})")
        connection.exec_driver_sql(
            f"INSERT INTO request ({columns}) VALUES ({values.format('req_2', 'joined', chr(39) + 'req_1' + chr(39))})")
    migrate.upgrade(url)
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT request_id, verdict, repeats FROM request").all()
        names = {column["name"] for column in inspect(connection).get_columns("request")}
    assert rows == [("req_1", "accepted", 0)]
    assert "joined_request_id" not in names
    with pytest.raises(Exception, match="CHECK"):
        with engine.begin() as connection:
            connection.exec_driver_sql("UPDATE request SET verdict = 'joined'")


def test_a_list_kept_before_expiry_counts_as_expired(tmp_path):
    """0005: a list with no expiry is given the moment it was received, so the
    node waits for a current one rather than trusting it for ever."""
    url = f"sqlite:///{tmp_path}/old.db"
    migrate.upgrade(url, "0004")
    engine = db.make_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO federation_list (version, raw, signature, nodes, received_at) "
            "VALUES (14, x'00', 'sig', '[]', '2026-01-01 00:00:00')")
    migrate.upgrade(url)
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT version, expires_at, received_at FROM federation_list").all()
    assert rows == [(14, "2026-01-01 00:00:00", "2026-01-01 00:00:00")]
    with pytest.raises(Exception, match="NOT NULL"):
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO federation_list (version, raw, signature, nodes, "
                "received_at) VALUES (15, x'00', 'sig', '[]', '2026-01-02 00:00:00')")


def test_a_password_with_a_percent_sign_reaches_alembic():
    config = migrate._config("postgresql://u:p%40ss@host/db")
    assert config.get_main_option("sqlalchemy.url") == "postgresql://u:p%40ss@host/db"


def test_a_missing_directory_is_named():
    with pytest.raises(Exception, match="does not exist"):
        db.make_engine("sqlite:////no/such/place/agent.db")


def test_importing_the_store_opens_nothing(tmp_path):
    """The API must not start needing a database because a module was imported."""
    target = tmp_path / "untouched.db"
    code = "import store.repo, store.seed, store.migrate"
    subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, check=True,
                   env={**os.environ, "BIOCHEF_DB_URL": f"sqlite:///{target}"})
    assert not target.exists()


def test_the_limits_check_comes_with_0018_and_goes_with_it(tmp_path):
    """0018: node_status keeps the limits check at start, and going down drops it."""
    url, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        repo.record_limits_check(session, ok=False, detail="memory.max max", now=NOW)
    migrate.downgrade(url, "0017")
    columns = {column["name"] for column in inspect(engine).get_columns("node_status")}
    assert not {"limits_checked_at", "limits_check_ok", "limits_check_detail"} & columns
    assert "network_check_ok" in columns, "only the limits check's columns go"
    migrate.upgrade(url)
    assert migrate.is_current(engine)
    with db.writing(engine) as session:
        repo.record_limits_check(session, ok=True, detail="had them", now=NOW)
    with db.reading(engine) as session:
        status = repo.node_status(session)
        assert (status.limits_check_ok, status.limits_check_detail) == (True, "had them")


def test_study_ended_comes_with_0019_and_turns_back_into_study_not_approved(tmp_path):
    """0019: study_ended; going down, it is study_not_approved again, check 3's code."""
    url, engine = fresh_database(tmp_path)
    codes = {"req_1": "study_ended", "req_2": "study_not_approved", "req_3": "expired"}
    with db.writing(engine) as session:
        for request_id, code in codes.items():
            add_request(session, request_id)
            repo.set_verdict(session, request_id, Verdict.REFUSED, failed_check=code)
    migrate.downgrade(url, "0018")
    with engine.connect() as connection:
        rows = dict(connection.exec_driver_sql(
            "SELECT request_id, failed_check FROM request").all())
    assert rows == {"req_1": "study_not_approved", "req_2": "study_not_approved",
                    "req_3": "expired"}
    with pytest.raises(Exception, match="CHECK"):
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE request SET failed_check = 'study_ended' WHERE request_id = 'req_1'")
    migrate.upgrade(url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE request SET failed_check = 'study_ended' WHERE request_id = 'req_1'")
    assert migrate.is_current(engine)


def test_0020_keeps_the_signed_ends_and_going_down_drops_them(tmp_path):
    url, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        add_version(session)
        repo.put_study_end(session, study_id="st-01", version=1, ends_at=NOW, at=NOW,
                           raw=b"{}")
    migrate.downgrade(url, "0019")
    with engine.connect() as connection:
        tables = {row[0] for row in connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "study_end" not in tables
    migrate.upgrade(url)
    assert migrate.is_current(engine)
