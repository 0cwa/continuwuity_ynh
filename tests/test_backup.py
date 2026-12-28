"""Exercise the real shell snapshot helper with a simulated systemd service."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1]

HARNESS = r'''
set -eu
source "$PACKAGE/scripts/_backup.sh"

ynh_die() { printf '%s\n' "$*" >&2; exit 1; }
ynh_print_warn() { printf '%s\n' "$*" >&2; }
python3() {
    if [[ "${1:-}" == "$PACKAGE/conf/s3_snapshot.py" ]]; then
        local operation="$2" manifest="${4:-}"
        [[ -n "${media_s3_secret_access_key:-}" && -n "${media_s3_access_key_id:-}" ]] || return 40
        [[ "$*" != *"$media_s3_secret_access_key"* && "$*" != *"$media_s3_access_key_id"* ]] || return 39
        printf 's3:%s:%s\n' "$operation" "$(cat "$STATE_FILE")" >> "$EVENTS_FILE"
        [[ "$(cat "$STATE_FILE")" == inactive ]] || return 41
        [[ "${FAIL_S3_HELPER:-0}" != 1 ]] || return 28
        printf '{"schema_version":1}\n' > "$manifest"
        return 0
    fi
    command python3 "$@"
}
systemctl() {
    case "$1" in
        show) cat "$STATE_FILE" ;;
        stop)
            printf 'stop\n' >> "$EVENTS_FILE"
            [[ "${FAIL_STOP:-0}" != 1 ]] || return 17
            printf 'inactive\n' > "$STATE_FILE"
            ;;
        start)
            printf 'start\n' >> "$EVENTS_FILE"
            [[ "${FAIL_START:-0}" != 1 ]] || return 19
            printf 'active\n' > "$STATE_FILE"
            # Simulate the server writing immediately after restart.
            printf 'changed after restart\n' > "$data_dir/CURRENT"
            ;;
        *) return 99 ;;
    esac
}
du() {
    if [[ "${FAIL_DU:-0}" == 1 ]]; then
        printf '1234\t%s\n' "$data_dir"
        return 29
    fi
    command du "$@"
}
df() {
    if [[ "${FAIL_DF:-0}" == 1 ]]; then
        printf 'Filesystem 1B-blocks Used Available Capacity Mounted\n'
        printf 'simulated 200000000 0 200000000 0%% /\n'
        return 31
    fi
    if [[ "${FAIL_CAPACITY:-0}" == 1 ]]; then
        printf 'Filesystem 1B-blocks Used Available Capacity Mounted\n'
        printf 'limited 1000 999 1 99%% /\n'
    else
        command df "$@"
    fi
}
findmnt() {
    if [[ "${TEST_MEDIA_MOUNT:-0}" == 1 ]]; then
        printf '/\n%s\n' "$data_dir/media"
    elif [[ "${TEST_DATA_MOUNT:-0}" == 1 ]]; then
        printf '/\n%s\n' "$data_dir"
    elif [[ "${TEST_NESTED_MOUNT:-0}" == 1 ]]; then
        printf '/\n%s\n' "$data_dir/rocksdb"
    else
        command findmnt "$@"
    fi
}
find() {
    printf '%s\n' "$*" >> "$FIND_CALLS_FILE"
    command find "$@"
}
ynh_systemctl() {
    local action= service= argument
    for argument in "$@"; do
        case "$argument" in
            --action=*) action="${argument#*=}" ;;
            --service=*) service="${argument#*=}" ;;
        esac
    done
    systemctl "$action" "$service"
}
cp() {
    printf 'copy:%s\n' "$(cat "$STATE_FILE")" >> "$EVENTS_FILE"
    [[ "$(cat "$STATE_FILE")" == inactive ]] || return 31
    if [[ "${FAIL_PARTIAL_COPY:-0}" == 1 ]]; then
        local destination="${@: -1}"
        mkdir -p -- "$destination/$app"
        command cp -- "$data_dir/CURRENT" "$destination/$app/CURRENT"
        return 23
    fi
    [[ "${FAIL_COPY:-0}" != 1 ]] || return 23
    command cp "$@"
    if [[ "${INVALID_STAGED_MARKER:-0}" == 1 ]]; then
        local destination="${@: -1}"
        rm -f -- "$destination/$app/CURRENT"
    fi
}
mv() {
    if [[ "${CREATE_SNAPSHOT_BEFORE_MOVE:-0}" == 1 ]]; then
        mkdir -- "${@: -1}"
    fi
    command mv "$@"
}

trap 'printf "parent-exit\n" >> "$EVENTS_FILE"' EXIT
continuwuity_snapshot_data
'''


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Keep the host's rclone out of both local and S3 backup tests.
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in (
            "awk", "bash", "cat", "cp", "df", "dirname", "du", "find", "findmnt",
            "mkdir", "mktemp", "mv", "realpath", "rm",
        ):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.data = self.root / "source" / "continuwuity"
        self.data.mkdir(parents=True)
        (self.data / "CURRENT").write_text("original database\n")
        (self.data / "media").mkdir()
        (self.data / "media" / "example").write_bytes(b"media payload")
        self.backup = self.root / "backup"
        self.backup.mkdir()
        self.state = self.root / "state"
        self.state.write_text("active\n")
        self.events = self.root / "events"
        self.events.touch()
        self.find_calls = self.root / "find-calls"
        self.find_calls.touch()
        self.snapshot = self.backup / str(self.data).lstrip("/")

    def run_snapshot(self, **overrides):
        env = dict(os.environ)
        env.update(
            PATH=str(self.bin),
            PACKAGE=str(PACKAGE),
            YNH_APP_BASEDIR=str(PACKAGE),
            app="continuwuity",
            data_dir=str(self.data),
            YNH_APP_BACKUP_DIR=str(self.backup),
            STATE_FILE=str(self.state),
            EVENTS_FILE=str(self.events),
            FIND_CALLS_FILE=str(self.find_calls),
        )
        env.update(overrides)
        return subprocess.run(
            ["bash", "-c", HARNESS], env=env, capture_output=True, text=True
        )

    def event_lines(self):
        return self.events.read_text().splitlines()

    def test_snapshot_is_copied_while_stopped_and_survives_live_writes(self):
        result = self.run_snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "start", "parent-exit"]
        )
        self.assertEqual((self.snapshot / "CURRENT").read_text(), "original database\n")
        self.assertEqual((self.data / "CURRENT").read_text(), "changed after restart\n")
        self.assertEqual((self.snapshot / "media/example").read_bytes(), b"media payload")

    def test_previously_stopped_service_is_left_stopped(self):
        self.state.write_text("inactive\n")
        result = self.run_snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.event_lines(), ["stop", "copy:inactive", "parent-exit"])
        self.assertEqual(self.state.read_text(), "inactive\n")

    def test_activating_service_is_stopped_and_restarted(self):
        self.state.write_text("activating\n")
        result = self.run_snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "start", "parent-exit"]
        )

    def test_failed_copy_still_restarts_service_and_preserves_failure(self):
        result = self.run_snapshot(FAIL_COPY="1")
        self.assertEqual(result.returncode, 23)
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "start", "parent-exit"]
        )
        self.assertFalse(self.snapshot.exists())

    def test_partial_copy_is_removed_and_never_published(self):
        result = self.run_snapshot(FAIL_PARTIAL_COPY="1")
        self.assertEqual(result.returncode, 23)
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "start", "parent-exit"]
        )
        self.assertFalse(self.snapshot.exists())
        staging_paths = [
            path
            for path in self.backup.rglob("*")
            if path.name.startswith(".continuwuity.snapshot.")
        ]
        self.assertEqual(staging_paths, [])

    def test_snapshot_created_after_preflight_is_not_overwritten(self):
        result = self.run_snapshot(CREATE_SNAPSHOT_BEFORE_MOVE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("appeared during copying", result.stderr)
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "start", "parent-exit"]
        )
        self.assertTrue(self.snapshot.is_dir())
        self.assertEqual(list(self.snapshot.iterdir()), [])
        staging_paths = [
            path
            for path in self.backup.rglob("*")
            if path.name.startswith(".continuwuity.snapshot.")
        ]
        self.assertEqual(staging_paths, [])

    def test_failed_stop_prevents_copy(self):
        result = self.run_snapshot(FAIL_STOP="1")
        self.assertEqual(result.returncode, 17)
        self.assertEqual(self.event_lines(), ["stop", "start", "parent-exit"])
        self.assertFalse(self.snapshot.exists())

    def test_failed_restart_fails_backup(self):
        result = self.run_snapshot(FAIL_START="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not be restarted", result.stderr)
        self.assertEqual(self.event_lines()[-1], "parent-exit")

    def test_upgrade_flags_do_not_omit_database_or_media(self):
        result = self.run_snapshot(BACKUP_CORE_ONLY="1", do_not_backup_data="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.snapshot / "CURRENT").is_file())
        self.assertTrue((self.snapshot / "media/example").is_file())

    def test_insufficient_staging_space_fails_before_stopping_database(self):
        result = self.run_snapshot(FAIL_CAPACITY="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Insufficient free space", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertFalse(self.snapshot.exists())

    def test_mounted_media_is_rejected_before_service_stop(self):
        result = self.run_snapshot(TEST_MEDIA_MOUNT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Mounted media", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertEqual(self.find_calls.read_text(), "")
        self.assertFalse(self.snapshot.exists())

    def test_nested_symlinked_media_is_rejected_before_service_stop(self):
        external_media = self.root / "mounted-media"
        external_media.mkdir()
        (self.data / "media" / "remote").symlink_to(
            external_media, target_is_directory=True
        )

        result = self.run_snapshot()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Symlinked media", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertFalse(self.snapshot.exists())

    def test_data_root_or_nested_mount_is_rejected_before_service_stop(self):
        for flag in ("TEST_DATA_MOUNT", "TEST_NESTED_MOUNT"):
            with self.subTest(flag=flag):
                # Each subtest starts with a fresh event log.
                self.events.write_text("")
                result = self.run_snapshot(**{flag: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Mounted media", result.stderr)
                self.assertEqual(self.event_lines(), ["parent-exit"])
                self.assertFalse(self.snapshot.exists())

    def test_failed_size_probe_with_partial_output_does_not_stop_service(self):
        result = self.run_snapshot(FAIL_DU="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unable to measure", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertFalse(self.snapshot.exists())

    def test_failed_capacity_probe_with_plausible_output_does_not_stop_service(self):
        result = self.run_snapshot(FAIL_DF="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unable to check", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertFalse(self.snapshot.exists())

    def test_unsafe_data_path_is_rejected_before_stop(self):
        result = self.run_snapshot(data_dir=str(self.root / "source"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsafe data directory", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])

    def test_symlink_data_path_is_rejected_before_stop(self):
        alternate = self.root / "alternate"
        alternate.mkdir()
        link = alternate / "continuwuity"
        link.symlink_to(self.data, target_is_directory=True)
        result = self.run_snapshot(data_dir=str(link))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.event_lines(), ["parent-exit"])

    def test_existing_snapshot_is_never_overwritten(self):
        self.snapshot.mkdir(parents=True)
        (self.snapshot / "CURRENT").write_text("previous snapshot\n")
        result = self.run_snapshot()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.snapshot / "CURRENT").read_text(), "previous snapshot\n")
        self.assertEqual(self.event_lines(), ["parent-exit"])

    def test_invalid_rocksdb_marker_is_rejected_before_stopping_service(self):
        marker = self.data / "CURRENT"
        external_marker = self.root / "external-CURRENT"
        external_marker.write_text("outside data directory\n")

        for mode in ("missing", "empty", "symlink"):
            with self.subTest(mode=mode):
                self.events.write_text("")
                marker.unlink(missing_ok=True)
                if mode == "empty":
                    marker.write_text("")
                elif mode == "symlink":
                    marker.symlink_to(external_marker)

                result = self.run_snapshot()

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("RocksDB CURRENT marker", result.stderr)
                self.assertEqual(self.event_lines(), ["parent-exit"])
                self.assertFalse(self.snapshot.exists())

                marker.unlink(missing_ok=True)
                marker.write_text("original database\n")

    def test_invalid_rocksdb_marker_in_staged_copy_is_never_published(self):
        result = self.run_snapshot(INVALID_STAGED_MARKER="1")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "copied data snapshot lacks a valid RocksDB CURRENT marker", result.stderr
        )
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "start", "parent-exit"]
        )
        self.assertFalse(self.snapshot.exists())
        staging_paths = [
            path
            for path in self.backup.rglob("*")
            if path.name.startswith(".continuwuity.snapshot.")
        ]
        self.assertEqual(staging_paths, [])

    def run_s3_snapshot(self, *, with_rclone=True, **overrides):
        (self.data / "media" / "example").unlink()
        if with_rclone:
            # Only the stubbed Python helper should handle remote operations.
            (self.bin / "rclone").symlink_to(shutil.which("false"))
        return self.run_snapshot(
            media_backend="s3",
            media_s3_key_prefix="continuwuity/media",
            media_s3_endpoint="https://s3.example.test",
            media_s3_region="us-east-1",
            media_s3_bucket="live-media",
            media_s3_backup_bucket="media-snapshots",
            media_s3_access_key_id="access-secret-test",
            media_s3_secret_access_key="private-secret-test",
            **overrides,
        )

    def test_missing_rclone_rejects_s3_backup_before_service_stop(self):
        result = self.run_s3_snapshot(with_rclone=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rclone", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertFalse(self.snapshot.exists())
        self.assertFalse((self.backup / "continuwuity-s3-media.json").exists())

    def test_s3_backup_matches_stopped_database_with_verified_manifest(self):
        result = self.run_s3_snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.event_lines(),
            ["stop", "copy:inactive", "s3:create:inactive", "start", "parent-exit"],
        )
        self.assertTrue((self.snapshot / "CURRENT").is_file())
        manifest = self.backup / "continuwuity-s3-media.json"
        self.assertEqual(manifest.read_text(), '{"schema_version":1}\n')

    def test_s3_snapshot_failure_restarts_service_without_publishing_database(self):
        result = self.run_s3_snapshot(FAIL_S3_HELPER="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not create and verify the remote S3 media snapshot", result.stderr)
        self.assertEqual(
            self.event_lines(), ["stop", "copy:inactive", "s3:create:inactive", "start", "parent-exit"]
        )
        self.assertFalse(self.snapshot.exists())
        self.assertFalse((self.backup / "continuwuity-s3-media.json").exists())

    def test_s3_backup_refuses_local_media_and_empty_prefix_before_stopping(self):
        result = self.run_snapshot(
            media_backend="s3",
            media_s3_key_prefix="continuwuity/media",
            media_s3_region="us-east-1",
            media_s3_bucket="live-media",
            media_s3_backup_bucket="media-snapshots",
            media_s3_access_key_id="access-secret-test",
            media_s3_secret_access_key="private-secret-test",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Local media files exist", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])
        self.assertFalse(self.snapshot.exists())

        (self.data / "media" / "example").unlink()
        self.events.write_text("")
        result = self.run_snapshot(media_backend="s3", media_s3_key_prefix="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nonempty live key prefix", result.stderr)
        self.assertEqual(self.event_lines(), ["parent-exit"])


if __name__ == "__main__":
    unittest.main()
