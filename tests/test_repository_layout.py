import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


HOSTING = Path(__file__).resolve().parents[1]
WORKSPACE = HOSTING.parent


class RepositoryLayoutTest(unittest.TestCase):
    def test_registered_applications_use_sibling_sources_and_private_databases(self):
        registry = json.loads((HOSTING / "projects.json").read_text())
        self.assertEqual(
            {project["id"] for project in registry["projects"]},
            {"bucefalogol", "glorious-magra"},
        )
        for project in registry["projects"]:
            with self.subTest(project=project["id"]):
                directory = HOSTING / project["directory"]
                result = subprocess.run(
                    [
                        "docker", "compose", "--project-directory", str(directory),
                        "--env-file", str(directory / project["validation_env_file"]),
                        "-f", str(directory / project["compose_file"]),
                        "config", "--format", "json",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                config = json.loads(result.stdout)
                source = WORKSPACE / (
                    "bucefalogol" if project["id"] == "bucefalogol" else "glorious_magra"
                )
                self.assertEqual(config["services"]["backend"]["build"]["context"], str(source))
                self.assertEqual(config["services"]["frontend"]["build"]["context"], str(source))
                frontend_dockerfile = config["services"]["frontend"]["build"]["dockerfile"]
                self.assertTrue((source / frontend_dockerfile).is_file())
                self.assertTrue(all(not service.get("ports") for service in config["services"].values()))
                self.assertNotIn("ingress", config["services"]["db"]["networks"])
                self.assertNotIn("app:football:sync", json.dumps(config["services"]))

    def test_registry_validation(self):
        result = subprocess.run(
            ["python3", str(HOSTING / "hostctl.py"), "registry", "validate"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 projects valid", result.stdout)

    def test_shared_football_cron_reports_failure_and_recovers(self):
        lines = (HOSTING / "README.md").read_text().splitlines()
        entries = [
            line for line in lines
            if line.startswith("* * * * * ") and "app:football:sync" in line
        ]
        self.assertEqual(len(entries), 1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "football-sync.log"
            arguments = root / "arguments"
            docker = root / "docker"
            docker.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$@" >> "$ARGUMENTS"\n'
                'if [ "$BACKEND_UNAVAILABLE" = 1 ]; then echo "backend unavailable" >&2; exit 1; fi\n'
                'echo "football_sync.completed"\n'
            )
            docker.chmod(0o755)
            command = entries[0][len("* * * * * "):]
            command = command.replace("/home/usuario", str(root))
            command = command.replace("/usr/bin/docker", str(docker))
            command = command.replace("/var/log/bucefalogol/football-sync.log", str(log))
            environment = {**os.environ, "ARGUMENTS": str(arguments), "BACKEND_UNAVAILABLE": "1"}
            failed = subprocess.run(["sh", "-c", command], env=environment, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("backend unavailable", log.read_text())
            environment["BACKEND_UNAVAILABLE"] = "0"
            recovered = subprocess.run(["sh", "-c", command], env=environment, check=False)
            self.assertEqual(recovered.returncode, 0)
            self.assertIn("football_sync.completed", log.read_text())
            args = arguments.read_text().splitlines()
            self.assertIn(str(root / "hosting/projects/bucefalogol/compose.yml"), args)
            self.assertIn(str(root / "hosting/projects/bucefalogol/.env"), args)
            self.assertIn("exec", args)
            self.assertIn("-T", args)
            self.assertIn("--no-interaction", args)


if __name__ == "__main__":
    unittest.main()
