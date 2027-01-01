import json
from pathlib import Path
import tempfile
import unittest

from utils.version import (
    DEFAULT_VERSION_FILE,
    ServerVersionInfo,
    load_server_version_info,
)


class ServerVersionTests(unittest.TestCase):
    def test_repo_version_file_starts_at_1_3_0_plus_81(self):
        info = load_server_version_info(
            env={},
            version_file=DEFAULT_VERSION_FILE,
            build_info_file=Path("/nonexistent/build_info.json"),
        )
        self.assertEqual(info.version, "1.3.0")
        self.assertEqual(info.build_number, 81)
        self.assertEqual(info.full_version, "1.3.0+81")
        self.assertEqual(info.git_sha, "unknown")
        self.assertEqual(info.built_at, "unknown")

    def test_build_info_json_overrides_version_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version_file = root / "VERSION"
            build_info_file = root / "build_info.json"
            version_file.write_text("1.3.0+81\n", encoding="utf-8")
            build_info_file.write_text(
                json.dumps(
                    {
                        "version": "1.3.0",
                        "build_number": 82,
                        "git_sha": "abc1234",
                        "built_at": "2027-01-01T07:20:00Z",
                    }
                ),
                encoding="utf-8",
            )

            info = load_server_version_info(
                env={},
                version_file=version_file,
                build_info_file=build_info_file,
            )
            self.assertEqual(
                info,
                ServerVersionInfo(
                    version="1.3.0",
                    build_number=82,
                    git_sha="abc1234",
                    built_at="2027-01-01T07:20:00Z",
                ),
            )
            self.assertEqual(info.full_version, "1.3.0+82")

    def test_env_vars_override_build_info_and_version_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version_file = root / "VERSION"
            build_info_file = root / "build_info.json"
            version_file.write_text("1.3.0+81\n", encoding="utf-8")
            build_info_file.write_text(
                json.dumps({"version": "1.3.0", "build_number": 82, "git_sha": "old"}),
                encoding="utf-8",
            )

            info = load_server_version_info(
                env={
                    "APP_VERSION": "1.4.0",
                    "BUILD_NUMBER": "90",
                    "GIT_SHA": "deadbeef",
                    "BUILT_AT": "2027-01-02T00:00:00Z",
                },
                version_file=version_file,
                build_info_file=build_info_file,
            )
            self.assertEqual(info.to_dict(), {
                "version": "1.4.0",
                "build_number": 90,
                "full_version": "1.4.0+90",
                "git_sha": "deadbeef",
                "built_at": "2027-01-02T00:00:00Z",
            })

    def test_empty_env_vars_do_not_shadow_build_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version_file = root / "VERSION"
            build_info_file = root / "build_info.json"
            version_file.write_text("1.3.0+81\n", encoding="utf-8")
            build_info_file.write_text(
                json.dumps({"version": "1.3.0", "build_number": 85, "git_sha": "1234567"}),
                encoding="utf-8",
            )

            info = load_server_version_info(
                env={"APP_VERSION": "", "BUILD_NUMBER": "", "GIT_SHA": "", "BUILT_AT": ""},
                version_file=version_file,
                build_info_file=build_info_file,
            )
            self.assertEqual(info.version, "1.3.0")
            self.assertEqual(info.build_number, 85)
            self.assertEqual(info.git_sha, "1234567")


if __name__ == "__main__":
    unittest.main()
