import sqlite3
from unittest.mock import MagicMock

import pytest

from gce_provider.db.initialize import main as init_db
from gce_provider.db.machines import MachineDao
from gce_provider.utils.constants import MachineState
from gce_provider.utils.model_utils import to_simple_namespace


@pytest.fixture
def machine_dao(tmp_path):
    db_path = tmp_path / "machines.db"
    config = to_simple_namespace(
        {
            "db_path": str(db_path),
            "hf_db_dir": str(tmp_path),
            "logger": MagicMock(),
            "auto_run_trim_db": False,
        }
    )
    init_db(config)

    with sqlite3.connect(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO machines (
                machine_name, request_id, gcp_zone, instance_group_manager,
                machine_state, operation_id
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "vm-a",
                    "request-1",
                    "us-central1-a",
                    "group-1",
                    MachineState.REQUESTED.value,
                    "operation-1",
                ),
                (
                    "vm-b",
                    "request-1",
                    "us-central1-a",
                    "group-1",
                    MachineState.REQUESTED.value,
                    "operation-1",
                ),
                (
                    "vm-unrelated",
                    "request-2",
                    "us-central1-a",
                    "group-2",
                    MachineState.REQUESTED.value,
                    "operation-2",
                ),
            ],
        )

    return MachineDao(config), db_path


def _instance_url(name):
    return (
        "https://compute.googleapis.com/compute/v1/projects/project-1/"
        f"zones/us-central1-a/instances/{name}"
    )


def _event(operation_type, request=None, resource_name=None):
    payload = {"response": {"operationType": operation_type}}
    if resource_name is not None:
        payload["resourceName"] = resource_name
    if request is not None:
        payload["request"] = request
    return to_simple_namespace(
        {
            "operation": {"id": "operation-event"},
            "protoPayload": payload,
        }
    )

def _machine_rows(db_path):
    with sqlite3.connect(db_path) as connection:
        return {
            row[0]: {
                "machine_state": row[1],
                "delete_operation_id": row[2],
                "delete_grace_period": row[3],
            }
            for row in connection.execute(
                """
                SELECT machine_name, machine_state, delete_operation_id, delete_grace_period
                FROM machines
                """
            )
        }


def test_create_instances_updates_requested_machines_and_returns_callback(machine_dao):
    dao, db_path = machine_dao
    event = _event(
        "compute.instanceGroupManagers.createInstances",
        request={"instances": [{"name": "vm-a"}, {"name": "vm-b"}]},
    )

    callback = dao.update_machine_state(event)

    assert callback == dao._handle_instances_created_callback
    rows = _machine_rows(db_path)
    assert rows["vm-a"]["machine_state"] == MachineState.CREATED.value
    assert rows["vm-b"]["machine_state"] == MachineState.CREATED.value
    assert rows["vm-unrelated"]["machine_state"] == MachineState.REQUESTED.value


def test_instance_insert_updates_state_without_regressing_later_state(machine_dao):
    dao, db_path = machine_dao
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE machines SET machine_state=? WHERE machine_name=?",
            (MachineState.DELETED.value, "vm-b"),
        )
    event = _event("insert", resource_name=_instance_url("vm-a"))

    result = dao.update_machine_state(event)

    assert result is None
    rows = _machine_rows(db_path)
    assert rows["vm-a"]["machine_state"] == MachineState.INSERTED.value
    assert rows["vm-b"]["machine_state"] == MachineState.DELETED.value
    assert rows["vm-unrelated"]["machine_state"] == MachineState.REQUESTED.value


def test_group_instance_delete_marks_all_requested_instances(machine_dao):
    dao, db_path = machine_dao
    event = _event(
        "compute.instanceGroupManagers.deleteInstances",
        request={"instances": [_instance_url("vm-a"), _instance_url("vm-b")]},
    )

    result = dao.update_machine_state(event)

    assert result is None
    rows = _machine_rows(db_path)
    assert rows["vm-a"]["machine_state"] == MachineState.DELETE_REQUESTED.value
    assert rows["vm-b"]["machine_state"] == MachineState.DELETE_REQUESTED.value
    assert rows["vm-unrelated"]["machine_state"] == MachineState.REQUESTED.value


def test_instance_delete_records_operation_and_clears_grace_period(machine_dao):
    dao, db_path = machine_dao
    event = _event("delete", resource_name=_instance_url("vm-a"))

    result = dao.update_machine_state(event)

    assert result is None
    rows = _machine_rows(db_path)
    assert rows["vm-a"]["machine_state"] == MachineState.DELETED.value
    assert rows["vm-a"]["delete_operation_id"] == "operation-event"
    assert rows["vm-a"]["delete_grace_period"] == 0
    assert rows["vm-unrelated"]["machine_state"] == MachineState.REQUESTED.value


@pytest.mark.parametrize(
    "event",
    [
        _event("some.unhandled.operation"),
        to_simple_namespace(
            {
                "operation": {"id": "operation-event"},
                "protoPayload": {},
            }
        ),
    ],
)
def test_unhandled_event_doesnt_change_machine_states(machine_dao, event):
    dao, db_path = machine_dao
    before = _machine_rows(db_path)

    result = dao.update_machine_state(event)

    assert result is None
    assert _machine_rows(db_path) == before
