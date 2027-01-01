import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import publish  # noqa: E402

PUBLIC_URL = "https://images.example.org"


class EntryTest(unittest.TestCase):
    def test_entry(self):
        url = f"{PUBLIC_URL}/builds/20261228-r57/image.qcow2"
        self.assertEqual(
            publish.entry("nvidia-620", "20261228-r57", "620.70.10", url, "ab12"),
            {
                "name": "ubuntu-26.04-nvidia-620-20261228-r57",
                "display": "Ubuntu 26.04 LTS NVIDIA 620 (2026-12-28)",
                "url": url,
                "checksum": "{SHA-256}ab12",
                "ostype": "Other Ubuntu (64-bit)",
                "user": "ubuntu",
                "gpu_image": "nvidia-620",
                "driver": "620.70.10",
            },
        )

    def test_two_builds_of_one_day_get_different_names(self):
        names = {
            publish.entry("nvidia-580", version, "580.196.11", "u", "d")["name"]
            for version in ("20261228-r57", "20261228-r58")
        }
        self.assertEqual(len(names), 2)

    def test_bad_version_raises(self):
        for version in (
            "52177213765-1",
            "2026128-r57",
            "20261228-57",
            "20261228-r",
            "20261228-r57x",
            "20261332-r1",
            "",
        ):
            with self.subTest(version=version), self.assertRaises(ValueError):
                publish.entry("nvidia-620", version, "620.70.10", "u", "d")

    def test_bad_profile_raises(self):
        with self.assertRaises(ValueError):
            publish.entry("a100", "20261228-r57", "620.70.10", "u", "d")

    def test_driver_of_another_branch_raises(self):
        for driver in ("580.196.11", "620.70.10-0ubuntu1", ""):
            with self.subTest(driver=driver), self.assertRaises(ValueError):
                publish.entry("nvidia-620", "20261228-r57", driver, "u", "d")


class PublishImageTest(unittest.TestCase):
    def publish(self, existing):
        uploads, asked = [], []

        def exists(key):
            asked.append(key)
            return key in existing

        def upload(path, key, content_type):
            uploads.append(key)
            return f"{PUBLIC_URL}/{key}"

        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "image.qcow2"
            image.write_bytes(b"x")
            digest = publish.hashlib.sha256(b"x").hexdigest()
            Path(f"{image}.sha256").write_text(f"{digest}  image.qcow2\n")
            (Path(directory) / "nvidia-620.driver").write_text("620.70.10\n")
            with (
                mock.patch.object(publish, "exists", exists, create=True),
                mock.patch.object(publish, "upload", upload),
                mock.patch.dict(
                    publish.os.environ,
                    {
                        "IMAGE_VERSION": "20261228-r57",
                        "GITHUB_STEP_SUMMARY": f"{directory}/summary",
                    },
                ),
            ):
                try:
                    publish.publish_image("nvidia-620", image)
                    error = None
                except ValueError as raised:
                    error = str(raised)
        return uploads, asked, error

    def test_a_new_build_is_uploaded(self):
        uploads, asked, error = self.publish(set())
        self.assertIsNone(error)
        self.assertEqual(asked, ["builds/20261228-r57/image.qcow2"])
        self.assertEqual(
            uploads,
            [
                "builds/20261228-r57/image.qcow2",
                "builds/20261228-r57/image.qcow2.sha256",
            ],
        )

    def test_a_published_build_is_not_overwritten(self):
        uploads, _, error = self.publish({"builds/20261228-r57/image.qcow2"})
        self.assertEqual(uploads, [])
        self.assertIn("new run", error)


class ExistsTest(unittest.TestCase):
    def test_only_the_key_itself_counts(self):
        listing = {"Contents": [{"Key": "builds/v/image.qcow2.sha256"}]}
        with (
            mock.patch.object(publish, "BUCKET", "bucket"),
            mock.patch.object(
                publish.subprocess,
                "check_output",
                lambda cmd, **_: json.dumps(listing),
            ),
        ):
            self.assertFalse(publish.exists("builds/v/image.qcow2"))
            self.assertTrue(publish.exists("builds/v/image.qcow2.sha256"))


class PruneTest(unittest.TestCase):
    def prune(self, builds, current, keep):
        """builds: {version: day of January on which it was uploaded}"""
        listing = [
            {
                "Key": f"builds/{version}/{name}",
                "Size": 1,
                "LastModified": datetime.datetime(
                    2027, 1, day, tzinfo=datetime.UTC
                ).isoformat(),
            }
            for version, day in builds.items()
            for name in ("image.qcow2", "templates.toml")
        ]
        catalog = "".join(
            f'[[template]]\nurl = "{PUBLIC_URL}/builds/{current}/{name}"\n'
            for name in ("a.qcow2", "b.qcow2")
        )
        deleted = []

        def check_output(cmd, **_):
            if cmd[1] == "s3":
                return catalog
            return json.dumps({"Contents": listing})

        def run(cmd, **kwargs):
            if cmd[2] == "delete-objects":
                deleted.extend(
                    obj["Key"] for obj in json.loads(kwargs["input"])["Objects"]
                )
            return mock.Mock(stdout="{}")

        with (
            mock.patch.object(publish, "PUBLIC_URL", PUBLIC_URL),
            mock.patch.object(publish, "BUCKET", "bucket"),
            mock.patch.object(publish.subprocess, "check_output", check_output),
            mock.patch.object(publish.subprocess, "run", run),
            mock.patch.dict(publish.os.environ, {"GITHUB_STEP_SUMMARY": ""}),
            mock.patch("builtins.print"),
        ):
            publish.prune_images(True, keep)
        return {key.split("/")[1] for key in deleted}

    def test_keeps_the_latest_uploads_across_both_version_forms(self):
        builds = {
            "52000000000-1": 1,
            "52177213765-1": 2,
            "20270103-r1": 3,
            "20270104-r2": 4,
            "20270105-r3": 5,
        }
        self.assertEqual(
            self.prune(builds, "20270105-r3", 3),
            {"52000000000-1", "52177213765-1"},
        )

    def test_old_form_is_newer_when_uploaded_later(self):
        builds = {"20270101-r9": 1, "20270101-r10": 2, "52177213765-1": 3}
        self.assertEqual(self.prune(builds, "52177213765-1", 2), {"20270101-r9"})

    def test_catalogued_build_is_kept_however_old(self):
        builds = {"20270101-r1": 1, "20270102-r2": 2, "20270103-r3": 3}
        self.assertEqual(self.prune(builds, "20270101-r1", 2), {"20270102-r2"})


if __name__ == "__main__":
    unittest.main()
