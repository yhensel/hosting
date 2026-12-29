import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


HOSTING = Path(__file__).resolve().parents[1]
WORKSPACE = HOSTING.parent


class RepositoryLayoutTest(unittest.TestCase):
    def test_make_commands_target_registered_projects_and_propagate_failures(self):
        commands = {
            "update": ["up", "-d", "--build"],
            "migrate": [
                "run", "--rm", "backend", "php", "bin/console",
                "doctrine:migrations:migrate", "--no-interaction",
            ],
            "status": ["ps"],
            "logs": ["logs", "-f"],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = root / "docker"
            arguments = root / "arguments"
            docker.write_text(
                '#!/usr/bin/env python3\n'
                'import json, os, pathlib, sys\n'
                'args = sys.argv[1:]\n'
                'if "config" in args:\n'
                '    project = os.environ.get("MOCK_PROJECT_ID") or pathlib.Path('
                'args[args.index("--project-directory") + 1]).name\n'
                '    print(json.dumps({"services": {"frontend": {"networks": '
                '{"ingress": {"aliases": ["hosting-" + project]}}}}, '
                '"networks": {"ingress": {"name": "hosting_ingress"}}}))\n'
                'else:\n'
                '    pathlib.Path(os.environ["ARGUMENTS"]).write_text(json.dumps(args))\n'
                '    print("compose output")\n'
                '    sys.exit(int(os.environ.get("DOCKER_EXIT", "0")))\n'
            )
            docker.chmod(0o755)
            environment = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                           "ARGUMENTS": str(arguments)}
            for project_id in ("glorious-magra", "bucefalogol"):
                project = HOSTING / "projects" / project_id
                common = [
                    "compose", "-p", project_id, "--project-directory", str(project),
                ]
                if (project / ".env").is_file():
                    common += ["--env-file", str(project / ".env")]
                common += ["-f", str(project / "compose.yml")]
                for target, expected in commands.items():
                    with self.subTest(project=project_id, target=target):
                        result = subprocess.run(
                            ["make", "-f", str(HOSTING / "Makefile"),
                             target, f"PROJECT={project_id}"],
                            cwd=root, env=environment, capture_output=True, text=True,
                            check=False,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn("compose output", result.stdout)
                        self.assertEqual(json.loads(arguments.read_text()), common + expected)
            failed = subprocess.run(
                ["make", "-f", str(HOSTING / "Makefile"),
                 "update", "PROJECT=glorious-magra"],
                cwd=root, env={**environment, "DOCKER_EXIT": "1"},
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(failed.returncode, 0)
            for project_id in ("", "not-registered"):
                arguments.unlink(missing_ok=True)
                failed = subprocess.run(
                    ["make", "-f", str(HOSTING / "Makefile"),
                     "update", f"PROJECT={project_id}"],
                    cwd=root, env=environment, capture_output=True, text=True,
                    check=False,
                )
                self.assertNotEqual(failed.returncode, 0)
                self.assertFalse(arguments.exists())

            project = root / "custom" / "directory"
            project.mkdir(parents=True)
            (project / "production.yml").write_text("services: {}\n")
            (project / ".env").write_text("PROJECT_ID=custom-project\n")
            registry = root / "projects.json"
            registry.write_text(json.dumps({"projects": [{
                "id": "custom-project", "type": "full-app",
                "hostname": "custom.example.test", "directory": "custom/directory",
                "compose_file": "production.yml", "entry_service": "frontend",
            }]}))
            result = subprocess.run(
                ["python3", str(HOSTING / "hostctl.py"), "project", "compose",
                 "--registry", str(registry), "custom-project", "ps"],
                cwd=root, env={**environment, "MOCK_PROJECT_ID": "custom-project"},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(arguments.read_text()), [
                "compose", "-p", "custom-project", "--project-directory", str(project),
                "--env-file", str(project / ".env"), "-f", str(project / "production.yml"),
                "ps",
            ])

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
