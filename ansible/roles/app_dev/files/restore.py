#!/usr/bin/env python3
"""Gate app_dev startup on a safe, resumable PostgreSQL restore."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile


STATE_DIR = Path("/var/lib/anki-app-dev-restore")
JOURNAL = STATE_DIR / "pending.json"
VOLUME_LABEL = "org.anki-gen.app-dev.restore"
MARKER = "app_dev_restore.completed"
SERVICES = (
    ("keycloak_db", "KEYCLOAK"),
    ("source_sandbox_db", "SOURCE"),
    ("extractor_sandbox_db", "EXTRACTOR"),
    ("builder_sandbox_db", "BUILDER"),
    ("deck_sandbox_db", "DECK"),
    (None, "BILLING_SANDBOX"),
    ("notification_sandbox_db", "NOTIFICATION"),
)


class RestoreError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise RestoreError(message)


def command(args, label, *, input=None, stdin=None, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL):
    result = subprocess.run(
        args, input=input, stdin=stdin, stdout=stdout, stderr=stderr,
        check=False,
    )
    require(result.returncode == 0, f"{label} failed (exit {result.returncode})")
    return result.stdout


def save_state(state):
    # Write-ahead intent also fences off a normal app startup after interruption.
    with tempfile.NamedTemporaryFile(dir=STATE_DIR, delete=False) as handle:
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, JOURNAL)
    sync_state_dir()


def sync_state_dir():
    fd = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def unpack(archive, directory, source_names):
    expected = {f"{name}.dump": name for name in source_names}
    seen = set()
    root_seen = False
    archive_bytes = archive.stat().st_size
    with tarfile.open(archive, mode="r:") as tar:
        for member in tar:
            if member.isdir() and member.name in (".", "./") and not root_seen:
                root_seen = True
                continue
            name = member.name.removeprefix("./")
            require(
                member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not member.issparse()
                and name in expected and name not in seen
                and 5 <= member.size <= archive_bytes - member.offset_data,
                "unexpected, duplicate, non-regular or truncated tar member",
            )
            seen.add(name)
            with tar.extractfile(member) as source, (directory / name).open("xb") as target:
                magic = source.read(5)
                require(magic == b"PGDMP", f"{name} is not a custom PostgreSQL dump")
                target.write(magic)
                shutil.copyfileobj(source, target)
    require(seen == expected.keys(), "archive must contain exactly the seven expected dumps")


def bundle_digest(archive):
    digest = hashlib.sha256()
    with archive.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class Deployment:
    def __init__(self, args):
        self.compose = [
            "docker", "compose", "--project-directory", args.directory,
            "--env-file", args.env_file, "-f", args.compose_file,
        ]
        config = json.loads(command(self.compose + ["config", "--format", "json"], "Compose config"))
        self.project_name = config["name"]
        self.volume_config = config["volumes"]["postgres-data"]
        self.volume = self.volume_config["name"]
        env = config["services"]["postgres"]["environment"]
        self.admin = env["POSTGRES_USER"]
        self.maintenance = env["POSTGRES_DB"]
        billing = env["BILLING_DB_NAME"]
        self.targets = [
            {
                "source": name or args.billing_source,
                "db": name or billing,
                "owner": env.get(f"{prefix}_DB_USER"),
                "prefix": prefix,
            }
            for name, prefix in SERVICES
        ]
        names = ["POSTGRES_USER", "POSTGRES_DB", "BILLING_DB_NAME"]
        for _, prefix in SERVICES:
            names.extend([f"{prefix}_DB_USER", f"{prefix}_DB_PASSWORD"])
        self.expected_env = {name: env.get(name) for name in names}

    def volume_id(self):
        names = command(["docker", "volume", "ls", "--format", "{{.Name}}"], "volume list")
        if self.volume.encode() not in names.splitlines():
            return None
        info, = json.loads(command(["docker", "volume", "inspect", self.volume], "volume inspection"))
        require(info["CreatedAt"], "PostgreSQL volume has no creation identity")
        return [self.volume, info["CreatedAt"], (info.get("Labels") or {}).get(VOLUME_LABEL)]

    def create_volume(self, nonce):
        config = self.volume_config
        require(not config.get("external") and config.get("driver", "local") == "local"
                and not (config.get("driver_opts") or config.get("labels")),
                "automatic first restore requires the default local PostgreSQL volume")
        command(["docker", "volume", "create",
                 "--label", f"com.docker.compose.project={self.project_name}",
                 "--label", "com.docker.compose.volume=postgres-data",
                 "--label", f"{VOLUME_LABEL}={nonce}", self.volume],
                "create PostgreSQL volume")

    def postgres(self, args, label, **kwargs):
        return command(self.compose + ["exec", "-T", "postgres", *args], label, **kwargs)

    def sql(self, db, label, script=None, *, source=None, variables=None, transaction=False):
        args = [
            "psql", "-X", "-w", "-qAt", "-U", self.admin, "-d", db,
            "-v", "ON_ERROR_STOP=1",
        ]
        for key, value in (variables or {}).items():
            args.extend(["-v", f"{key}={value}"])
        if transaction:
            args.append("--single-transaction")
        return self.postgres(
            args + ["-f", "-"], label,
            input=None if script is None else script.encode(), stdin=source,
        ).decode().strip()

    def no_services(self):
        running = command(
            self.compose + ["ps", "--all", "--status", "running", "--status", "paused",
                            "--status", "restarting", "--services"], "running services"
        ).decode().splitlines()
        require(not (set(running) - {"postgres"}), "stop the app_dev stack before requesting restore")

    def no_writers(self):
        for target in self.targets:
            db = target["db"]
            active = self.sql(
                self.maintenance, f"{db} writer check",
                """SELECT EXISTS (
                      SELECT FROM pg_stat_activity WHERE datname = :'db'
                      UNION ALL
                      SELECT FROM pg_prepared_xacts WHERE database = :'db'
                   );""", variables={"db": db},
            )
            require(active == "f", f"{db}: connected clients or prepared transactions; stop writers")

    def check_container(self):
        container = command(self.compose + ["ps", "-q", "postgres"], "PostgreSQL container lookup")
        ids = container.decode().splitlines()
        require(len(ids) == 1, "expected exactly one running PostgreSQL container")
        mounts = json.loads(command(
            ["docker", "inspect", "--format", "{{json .Mounts}}", ids[0]], "PostgreSQL mounts"
        ))
        require(any(mount.get("Type") == "volume" and mount.get("Name") == self.volume
                    and mount.get("Destination") == "/var/lib/postgresql/data" for mount in mounts),
                "running PostgreSQL does not use the selected volume")
        # Do not recreate a running PostgreSQL container to apply env changes:
        # recreation could disconnect the very writers we must refuse.
        actual = self.postgres(
            ["bash", "-ec", 'for name; do printf "%s\\0" "${!name}"; done',
             "bash", *self.expected_env],
            "read PostgreSQL container settings",
        )
        expected = b"".join((value or "").encode() + b"\0" for value in self.expected_env.values())
        require(actual == expected, "PostgreSQL container settings differ from the selected Compose env")

    def check_targets(self):
        sources = [target["source"] for target in self.targets]
        databases = [target["db"] for target in self.targets]
        owners = [target["owner"] for target in self.targets]
        require(
            all(re.fullmatch(r"[a-zA-Z0-9_.-]+", name or "") for name in sources)
            and len(set(sources)) == len(self.targets),
            "invalid or overlapping source dump names",
        )
        require(
            all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,63}", name or "") for name in databases + owners)
            and len(set(databases + [self.maintenance, "template0", "template1"])) == len(self.targets) + 3
            and self.admin not in owners
            and all(name != "postgres" for name in databases),
            "invalid, reserved or overlapping target database/role settings",
        )
        return sources

    def render(self, directory):
        for target in self.targets:
            name = target["source"]
            dump = directory / f"{name}.dump"
            with dump.open("rb") as source:
                toc = self.postgres(["pg_restore", "--list"], f"{name}: archive TOC", stdin=source)
            db_header = re.findall(rb"^; +dbname: (.+)$", toc, re.MULTILINE)
            require(db_header == [name.encode()], f"{name}: archive database name mismatch")
            require(not re.search(rb"^\d+; \d+ \d+ SCHEMA - app_dev_restore ", toc, re.MULTILINE),
                    f"{name}: source archive contains the reserved restore marker schema")
            with dump.open("rb") as source, (directory / f"{name}.sql").open("xb") as sql:
                sql.write(b'SET ROLE :"service_owner";\n')
                sql.flush()
                self.postgres(
                    ["pg_restore", "--file=-", "--exit-on-error", "--no-owner", "--no-privileges", "--no-tablespaces"],
                    f"{name}: render archive", stdin=source, stdout=sql,
                )
                sql.write(b"""
RESET ROLE;
CREATE SCHEMA app_dev_restore;
REVOKE ALL ON SCHEMA app_dev_restore FROM PUBLIC;
CREATE TABLE app_dev_restore.completed (token text NOT NULL);
INSERT INTO app_dev_restore.completed VALUES (:'restore_token');
""")

    def target_metadata(self, db):
        result = self.sql(
            self.maintenance, f"{db} metadata",
            """SELECT json_build_array(pg_get_userbyid(datdba), datconnlimit, datallowconn,
                                      rolcanlogin AND NOT rolsuper)
               FROM pg_database JOIN pg_roles ON pg_roles.oid = datdba
               WHERE datname = :'db';""",
            variables={"db": db},
        )
        return json.loads(result) if result else None

    def check_login(self, target):
        db, owner, prefix = (target[k] for k in ("db", "owner", "prefix"))
        who = self.postgres(
            ["bash", "-ec",
             'password_var=$3; export PGPASSWORD="${!password_var}"; test -n "$PGPASSWORD"; '
             'exec psql -X -w -qAt -h 127.0.0.1 -d "$1" -U "$2" -c "SELECT current_user"',
             "sh", db, owner, f"{prefix}_DB_PASSWORD"],
            f"{db} login with configured service credentials",
        )
        require(who.decode().strip() == owner, f"{db}: unexpected service role")

    def set_limits(self, limits):
        # Names are restricted to safe ASCII identifiers in check_targets().
        script = "\n".join(
            f'ALTER DATABASE "{db}" CONNECTION LIMIT {int(limit)};' for db, limit in limits.items()
        )
        self.sql(self.maintenance, "update target connection limits", script, transaction=True)

    def incomplete(self, state, directory, *, fenced=False, allow_completed=True):
        pending = []
        for target in self.targets:
            db = target["db"]
            old = self.target_metadata(db)
            if old is None:
                pending.append(target)
                continue
            owner, limit, allowed, login = old
            require(owner == target["owner"] and allowed and login,
                    f"{db}: target must allow connections and belong to its configured service login")
            require(limit != 0 or (fenced and db in state["limits"]),
                    f"{db}: target connection limit is zero")
            marker = self.sql(db, f"{db} marker lookup", f"SELECT to_regclass('{MARKER}') IS NOT NULL;")
            if marker == "t":
                require(allow_completed, f"{db}: target already contains a restore marker")
                token = self.sql(db, f"{db} restore marker", f"SELECT token FROM {MARKER};")
                require(token == state["token"], f"{db}: occupied by a different restore")
                continue
            # A schema-only TOC detects even empty user-created relations, functions,
            # schemas, extensions and other dumpable objects. Large objects need
            # their own check because schema-only dumps omit them.
            with tempfile.TemporaryFile(dir=directory) as schema:
                self.postgres(
                    ["pg_dump", "-w", "-Fc", "--schema-only", "--no-acl", "--no-comments",
                     "-U", self.admin, "-d", db],
                    f"{db} schema inventory", stdout=schema,
                )
                schema.seek(0)
                toc = self.postgres(["pg_restore", "--list"], f"{db} schema TOC", stdin=schema)
            blobs = self.sql(db, f"{db} large object check", "SELECT EXISTS (SELECT FROM pg_largeobject_metadata);")
            require(not re.search(rb"^\d+;", toc, re.MULTILINE) and blobs == "f",
                    f"{db}: target is not empty")
            pending.append(target)
        return pending

    def import_bundle(self, state, directory):
        self.no_services()
        self.no_writers()
        if state.get("limits"):
            # Recover a connection fence left by a killed process, with identical intent.
            self.set_limits(state["limits"])
            state.pop("limits")
            save_state(state)

        self.incomplete(state, directory)
        # Reuse the image's idempotent provisioning code: CREATE if missing only,
        # no reassignment of existing owners and no password resets.
        self.postgres(["bash", "/docker-entrypoint-initdb.d/01-databases.sh"], "target DB provisioning")
        pending = self.incomplete(state, directory)
        for target in self.targets:
            self.check_login(target)
        self.no_writers()
        state["limits"] = {target["db"]: self.target_metadata(target["db"])[1] for target in pending}
        save_state(state)
        if not pending:
            return

        try:
            self.set_limits(dict.fromkeys(state["limits"], 0))
            self.no_services()
            self.no_writers()
            # Recheck contents after fencing new non-superuser connections.
            pending = self.incomplete(state, directory, fenced=True)
            for target in pending:
                db = target["db"]
                with (directory / f'{target["source"]}.sql').open("rb") as sql:
                    self.sql(
                        db, f"{db} transactional restore", source=sql, transaction=True,
                        variables={"service_owner": target["owner"], "restore_token": state["token"]},
                    )
                self.no_writers()
        finally:
            self.set_limits(state["limits"])
            state.pop("limits")
            save_state(state)

    def restore(self, args, state, volume_id):
        sources = self.check_targets()
        self.no_services()
        archive = Path(args.archive)
        with tempfile.TemporaryDirectory(dir=archive.parent) as temp:
            directory = Path(temp)
            unpack(archive, directory, sources)
            intent = {"digest": bundle_digest(archive), "targets": self.targets, "volume": self.volume}
            if state:
                require(all(state.get(key) == value for key, value in intent.items()),
                        "pending restore requires the original archive, volume and target mapping")
                if state["volume_id"] is not None:
                    require(state["volume_id"] == volume_id, "pending restore volume identity changed")
            else:
                state = {**intent, "volume_id": volume_id}
            if state["volume_id"] is None:
                if "volume_nonce" not in state:
                    state["volume_nonce"] = secrets.token_hex(16)
                    save_state(state)
                if volume_id is None:
                    self.create_volume(state["volume_nonce"])
                    volume_id = self.volume_id()
                require(volume_id and volume_id[2] == state["volume_nonce"],
                        "unbound pending restore does not own the PostgreSQL volume")
                state["volume_id"] = volume_id
                save_state(state)

            command(self.compose + ["up", "--no-deps", "--no-recreate", "--wait",
                                    "--wait-timeout", "180", "postgres"],
                    "start PostgreSQL and wait for TCP health")
            require(self.volume_id() == state["volume_id"], "PostgreSQL volume changed during startup")
            self.check_container()
            cluster = self.sql(self.maintenance, "PostgreSQL cluster identity",
                               "SELECT system_identifier FROM pg_control_system();")
            require(cluster and state.get("cluster", cluster) == cluster, "PostgreSQL cluster identity changed")
            state["cluster"] = cluster
            state["token"] = hashlib.sha256(json.dumps(
                {**intent, "volume_id": state["volume_id"], "cluster": cluster}, sort_keys=True,
            ).encode()).hexdigest()
            self.render(directory)
            # Refusing a malformed backup or occupied pre-existing target must not
            # turn an otherwise runnable existing deployment into a pending restore.
            if not JOURNAL.exists():
                self.no_writers()
                self.incomplete(state, directory, allow_completed=False)
                for target in self.targets:
                    if self.target_metadata(target["db"]) is not None:
                        self.check_login(target)
            save_state(state)
            self.import_bundle(state, directory)
            JOURNAL.unlink()
            sync_state_dir()
        print("restored")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "restore", "up"))
    parser.add_argument("directory")
    parser.add_argument("env_file")
    parser.add_argument("compose_file")
    parser.add_argument("--explicit", action="store_true")
    parser.add_argument("--archive")
    parser.add_argument("--billing-source", default="billing_sandbox_db")
    args = parser.parse_args()
    os.umask(0o077)
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    with (STATE_DIR / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        deployment = Deployment(args)
        state = json.loads(JOURNAL.read_text()) if JOURNAL.exists() else None
        volume_id = deployment.volume_id()
        needed = state is not None or volume_id is None or args.explicit
        if args.action == "probe":
            print("restore" if needed else "skip")
        elif args.action == "restore":
            if needed:
                require(args.archive, "a decrypted archive is required for restore")
                deployment.restore(args, state, volume_id)
            else:
                print("skip")
        else:
            require(state is None and volume_id is not None,
                    "restore is pending or PostgreSQL volume is absent; run app_dev restore first")
            command(deployment.compose + ["up", "--build", "--wait", "--remove-orphans"],
                    "stack startup", stdout=None, stderr=None)
            print("started")


if __name__ == "__main__":
    try:
        main()
    except RestoreError as error:
        sys.exit(f"app_dev restore: {error}")
    except (OSError, ValueError, KeyError, tarfile.TarError):
        sys.exit("app_dev restore: could not read deployment config, restore state or archive")
