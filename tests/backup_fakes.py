"""Fake database client tools for the backup tests: Python scripts that behave like mariadb-dump / mariadb.

Each fake reads its behaviour from <name>.json next to it and records argv, environment and the content of the
--defaults-extra-file it was given into <name>.record.json (one JSON object per call, appended as a list).
"""
import gzip
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.backend.enums.general import BackupLabel
from app.backend.services.backups.carry_over import OUTGOING, CarryOverResult, CarryOverUnsupported
from app.backend.services.backups.client_tools import ClientTools
from app.backend.services.backups.manifest import FORMAT_VERSION, Manifest, backup_id, write_manifest

DUMP_BODY = (
    "/*M!999999\\- enable the sandbox mode */\n"
    "-- MariaDB dump 10.19  Distrib 11.8.6-MariaDB, for debian-linux-gnu (x86_64)\n"
    "--\n"
    "-- Host: 127.0.0.1    Database: radio_monitoring\n"
    "-- ------------------------------------------------------\n"
    "-- Server version\t11.8.6-MariaDB-0ubuntu0.26.04.1\n"
    "DROP TABLE IF EXISTS `a`;\n"
    "CREATE TABLE `a` (\n  `id` int(11) NOT NULL\n) ENGINE=InnoDB;\n"
    "INSERT INTO `a` VALUES (1),(2);\n"
    "DROP TABLE IF EXISTS `alembic_version`;\n"
    "CREATE TABLE `alembic_version` (\n  `version_num` varchar(32) NOT NULL\n) ENGINE=InnoDB;\n"
    "INSERT INTO `alembic_version` VALUES ('028_no_actor_foreign_keys');\n"
)

_SCRIPT = r'''
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
name = os.path.splitext(os.path.basename(__file__))[0]
behaviour = json.load(open(os.path.join(here, name + ".json"), encoding="utf-8"))
if "--version" in sys.argv:
    print(behaviour.get("version", name + " from 11.8.6-MariaDB, client 15.2"))
    sys.exit(0)
defaults = ""
for arg in sys.argv[1:]:
    if arg.startswith("--defaults-extra-file="):
        defaults = open(arg.split("=", 1)[1], encoding="utf-8").read()
record_path = os.path.join(here, name + ".record.json")
records = json.load(open(record_path, encoding="utf-8")) if os.path.exists(record_path) else []
records.append({"argv": sys.argv[1:], "env": dict(os.environ), "defaults": defaults,
                "stdin": sys.stdin.read() if behaviour.get("read_stdin") else None})
json.dump(records, open(record_path, "w", encoding="utf-8"))
time.sleep(behaviour.get("sleep", 0))
sys.stdout.buffer.write(behaviour.get("body", "").encode("utf-8"))
sys.stdout.flush()
sys.stderr.write(behaviour.get("stderr", ""))
sys.exit(behaviour.get("exit_code", 0))
'''


class FakeTool:
    def __init__(self, directory: Path, name: str):
        self.directory = directory
        self.name = name
        (directory / f"{name}.py").write_text(_SCRIPT, encoding="utf-8")
        if os.name == "nt":
            self.path = directory / f"{name}.cmd"
            self.path.write_text(f'@"{sys.executable}" "{directory / (name + ".py")}" %*\n', encoding="utf-8")
        else:
            self.path = directory / name
            self.path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{directory / (name + ".py")}" "$@"\n',
                                 encoding="utf-8")
            self.path.chmod(0o755)
        self.configure()

    def configure(self, **behaviour) -> None:
        (self.directory / f"{self.name}.json").write_text(json.dumps(behaviour), encoding="utf-8")

    def records(self) -> list:
        path = self.directory / f"{self.name}.record.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


class Fakes:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.dump = FakeTool(directory, "mariadb-dump")
        self.client = FakeTool(directory, "mariadb")
        self.dump.configure(body=DUMP_BODY)
        self.tools = ClientTools(dump=str(self.dump.path), client=str(self.client.path), product="mariadb")


FAKE_TABLES = ("alembic_version", "users")
FAKE_REVISION = "028_no_actor_foreign_keys"
FAKE_CARRY = CarryOverResult(revocations=1, certificates_added=2, users_added=((9, "u9"),), crl_number=7, sessions_ended=3)


class FakeBackend:
    def __init__(self, live_tables=("alembic_version", "users", "later_table"), connections=0, unsupported=(),
                 kept=(), fail_on=None, interrupt_on=None, staging_tables=FAKE_TABLES, staging_revision=FAKE_REVISION):
        self.calls = []
        self.live_tables = list(live_tables)
        self.connections = connections
        self.unsupported = list(unsupported)
        self.kept = list(kept)
        self.fail_on = fail_on
        self.interrupt_on = interrupt_on     # a step that raises KeyboardInterrupt (Ctrl-C), as the tool sees it
        self.staging_tables = list(staging_tables)
        self.staging_revision = staging_revision
        self.audits = []
        self.size = 1000
        self.tables_of = {}          # schema -> tables, overriding the defaults (e.g. a kept schema after a swap)
        self.existing = set()        # schemas create_schema refuses (already there)

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if self.interrupt_on == name or (self.interrupt_on == f"{name}_after_swap"
                                         and any(c[0] == "swap" for c in self.calls)):
            raise KeyboardInterrupt
        if self.fail_on == name:
            raise RuntimeError(f"{name} failed")

    def unsupported_objects(self, schema):
        self._call("unsupported_objects", schema)
        return self.unsupported

    def other_connections(self, schema):
        self._call("other_connections", schema)
        if isinstance(self.connections, list):
            return self.connections.pop(0) if len(self.connections) > 1 else self.connections[0]
        return self.connections

    def schema_size(self, schema):
        self._call("schema_size", schema)
        return self.size

    def create_schema(self, schema):
        self._call("create_schema", schema)
        if schema in self.existing:
            raise RuntimeError(f"{schema} exists")

    def drop_schema(self, schema):
        self._call("drop_schema", schema)

    def load_dump(self, path, schema):
        self._call("load_dump", Path(path).name, schema)

    def list_tables(self, schema):
        self._call("list_tables", schema)
        if schema in self.tables_of:
            return self.tables_of[schema]
        if schema.startswith("db_before_"):
            return []        # a kept schema created by this run, before any swap
        return self.live_tables if schema == "db" else self.staging_tables

    def revision(self, schema):
        self._call("revision", schema)
        return FAKE_REVISION if schema == "db" else self.staging_revision

    def carry_over(self, outgoing, incoming, now):
        """CARRY on the first pass; a second pass finds nothing new (carry_over is idempotent)"""
        first = not any(c[0] == "carry_over" for c in self.calls)
        self._call("carry_over", outgoing, incoming)
        if not first:
            return CarryOverResult(revocations=0, certificates_added=0, users_added=(), crl_number=7,
                                   sessions_ended=0)
        if self.fail_on == "too_old":
            raise CarryOverUnsupported("user_certificates")
        if self.fail_on == "live_incomplete":
            raise CarryOverUnsupported("users", OUTGOING)
        return FAKE_CARRY

    def user_differences(self, outgoing, incoming):
        self._call("user_differences", outgoing, incoming)
        return [(1, "u1", "is_active True->False")]

    def bump_auto_increment(self, outgoing, incoming):
        self._call("bump_auto_increment", outgoing, incoming)
        return 4

    def swap(self, db, live, incoming, source, keep_as):
        self._call("swap", tuple(live), tuple(incoming), source, keep_as)

    def audit(self, schema, action, details):
        self._call("audit", schema, action)
        self.audits.append(details)

    def kept_schemas(self, db):
        self._call("kept_schemas", db)
        return self.kept


def put_backup(directory: Path, revision=FAKE_REVISION, body=b"-- dump\n", database="db",
               uncompressed_bytes=None) -> Manifest:
    started = datetime(2026, 10, 21, 3, 15, 0, tzinfo=timezone.utc)
    data = gzip.compress(body)
    manifest = Manifest(
        format_version=FORMAT_VERSION, id=backup_id(started, BackupLabel.SCHEDULED), label=BackupLabel.SCHEDULED,
        started_at=started, finished_at=started, database=database, server_product="mariadb", server_version="11.8",
        dump_tool="d", migration_revision=revision, tables=FAKE_TABLES, file="dump.sql.gz", size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(), uncompressed_bytes=uncompressed_bytes,
    )
    folder = directory / manifest.id
    folder.mkdir(parents=True)
    (folder / "dump.sql.gz").write_bytes(data)
    write_manifest(folder, manifest)
    return manifest
