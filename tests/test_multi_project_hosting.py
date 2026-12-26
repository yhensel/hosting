import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib import error, request
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
HOSTCTL = ROOT / "hosting/hostctl.py"


class NoRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(
        self,
        request_message,
        response,
        code,
        message,
        headers,
        new_url,
    ):
        return None


class ProjectRegistryValidationTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="bucefalogol-hosting-registry-"
        )
        self.directory = Path(self.temp_dir.name)
        self.compose_file = self.directory / "compose.yml"
        self.compose_file.write_text(
            "services:\n"
            "  edge:\n"
            "    image: nginx:alpine\n"
            "    networks:\n"
            "      ingress:\n"
            "        aliases: [hosting-sample-app]\n"
            "  api:\n"
            "    image: nginx:alpine\n"
            "    networks: [private]\n"
            "  database:\n"
            "    image: postgres:16\n"
            "    networks: [private]\n"
            "networks:\n"
            "  ingress:\n"
            "    name: hosting_ingress\n"
            "    external: true\n"
            "  private:\n"
            "    internal: true\n"
        )
        (self.directory / "public").mkdir()
        (self.directory / "public/index.html").write_text("<h1>Sample</h1>\n")
        self.registry = self.directory / "projects.json"
        self.write_registry(
            [
                {
                    "id": "sample-app",
                    "type": "full-app",
                    "hostname": "app.example.test",
                    "directory": ".",
                    "compose_file": "compose.yml",
                    "entry_service": "edge",
                }
            ]
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_registry(self, projects):
        self.registry.write_text(json.dumps({"projects": projects}))

    def validate(self):
        return subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "registry",
                "validate",
                "--registry",
                str(self.registry),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_full_app_template_routes_http_entry_and_keeps_database_private(self):
        suffix = uuid4().hex[:8]
        project_id = f"full-{suffix}"
        hostname = f"{project_id}.localhost"
        project_root = self.directory / project_id
        project_root.mkdir()
        template_root = ROOT / "hosting/templates/full-app"
        for relative_path in (
            "compose.yml",
            "Dockerfile",
            ".dockerignore",
            "app/server.mjs",
        ):
            destination = project_root / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text((template_root / relative_path).read_text())
        secrets_dir = project_root / "secrets"
        secrets_dir.mkdir()
        password_file = secrets_dir / "postgres_password"
        password_file.write_text(uuid4().hex + uuid4().hex + "\n")
        password_file.chmod(0o600)
        env_file = project_root / ".env"
        env_file.write_text(f"PROJECT_ID={project_id}\n")
        env_file.chmod(0o600)
        compose = [
            "docker",
            "compose",
            "-p",
            project_id,
            "--project-directory",
            str(project_root),
            "-f",
            str(project_root / "compose.yml"),
            "--env-file",
            str(env_file),
        ]
        configuration = subprocess.run(
            compose + ["config", "--format", "json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(configuration.returncode, 0, configuration.stderr)
        config = json.loads(configuration.stdout)
        self.assertTrue(
            all(not service.get("ports") for service in config["services"].values())
        )
        self.assertIn(
            "hosting_ingress",
            {
        network["name"]
        for network in config["networks"].values()
        if network.get("name")
            },
        )
        database_networks = config["services"]["db"]["networks"]
        self.assertNotIn("ingress", database_networks)
        self.assertTrue(
            config["networks"]["private"]["internal"]
        )

        registry_path = self.directory / f"{project_id}.json"
        registry_path.write_text(
            json.dumps(
        {
            "projects": [
                {
                    "id": project_id,
                    "type": "full-app",
                    "hostname": hostname,
                    "directory": project_id,
                    "compose_file": "compose.yml",
                    "entry_service": "app",
                    "entry_port": 8080,
                }
            ]
        }
            )
        )
        validation = subprocess.run(
            [
        "python3",
        str(HOSTCTL),
        "registry",
        "validate",
        "--registry",
        str(registry_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(validation.returncode, 0, validation.stderr)

        caddyfile_path = self.directory / f"{project_id}.Caddyfile"
        rendered = subprocess.run(
            [
        "python3",
        str(HOSTCTL),
        "routes",
        "render",
        "--registry",
        str(registry_path),
        "--output",
        str(caddyfile_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        caddyfile = re.sub(
            rf"(?m)^{re.escape(hostname)} \{{$",
            f"{hostname} {{\n    tls internal",
            caddyfile_path.read_text(),
            count=1,
        )
        http_port = self.available_port()
        https_port = self.available_port()
        caddyfile = caddyfile.replace(
            f"https://{hostname}{{uri}}",
            f"https://{hostname}:{https_port}{{uri}}",
            1,
        )
        caddyfile_path.write_text(caddyfile)
        caddy_container = f"{project_id}-edge"
        network_created = False

        try:
            inspect_network = subprocess.run(
                ["docker", "network", "inspect", "hosting_ingress"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if inspect_network.returncode:
                self.run_checked(["docker", "network", "create", "hosting_ingress"])
                network_created = True
            self.run_checked(compose + ["up", "-d", "--wait", "--wait-timeout", "120"])
            self.run_checked(
                compose
                + [
                    "run",
                    "--rm",
                    "--no-deps",
                    "app",
                    "sh",
                    "-c",
                    "test ! -e /app/secrets/postgres_password && test ! -e /app/.env",
                ]
            )
            self.run_checked(
        [
            "docker",
            "run",
            "--detach",
            "--name",
            caddy_container,
            "--network",
            "hosting_ingress",
            "--publish",
            f"127.0.0.1:{http_port}:80",
            "--publish",
            f"127.0.0.1:{https_port}:443",
            "--volume",
            f"{caddyfile_path}:/etc/caddy/Caddyfile:ro",
            "caddy:2-alpine",
        ]
            )

            ssl_context = ssl._create_unverified_context()
            app_response = None
            last_error = None
            for _ in range(40):
                try:
                    app_response = self.read_url(
                        f"https://{hostname}:{https_port}/status",
                        hostname,
                        ssl_context,
                    )
                    break
                except (error.URLError, TimeoutError, ConnectionError) as caught:
                    last_error = str(caught)
                    time.sleep(0.5)
            self.assertIsNotNone(
                app_response,
                f"Full application did not become available: {last_error}",
            )
            self.assertEqual(app_response[0], 200, app_response[2])
            self.assertEqual(
                json.loads(app_response[2]),
                {"project": project_id, "path": "/status"},
            )

            can_resolve_database = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "hosting_ingress",
                    "node:24-alpine",
                    "node",
                    "-e",
                    "require('node:dns').lookup('db', error => process.exit(error ? 0 : 1))",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                can_resolve_database.returncode,
                0,
                "Database service name resolved from the shared ingress network.",
            )

            self.run_checked(
                compose
                + [
                    "exec",
                    "-T",
                    "db",
                    "psql",
                    "-U",
                    "app",
                    "-d",
                    "app",
                    "-c",
                    "CREATE TABLE hosting_persistence_check (value text); "
                    "INSERT INTO hosting_persistence_check VALUES ('retained');",
                ]
            )
            self.run_checked(compose + ["down", "--remove-orphans"])
            self.run_checked(
                compose + ["up", "-d", "--wait", "--wait-timeout", "120"]
            )
            persisted = subprocess.run(
                compose
                + [
                    "exec",
                    "-T",
                    "db",
                    "psql",
                    "-U",
                    "app",
                    "-d",
                    "app",
                    "-Atc",
                    "SELECT value FROM hosting_persistence_check;",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(persisted.returncode, 0, persisted.stderr)
            self.assertEqual(persisted.stdout.strip(), "retained")
        finally:
            subprocess.run(
                ["docker", "rm", "-f", caddy_container],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                compose + ["down", "--remove-orphans", "--volumes"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if network_created:
                subprocess.run(
                    ["docker", "network", "rm", "hosting_ingress"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_missing_full_app_secret_file_fails_registry_validation(self):
        project_id = f"missing-secret-{uuid4().hex[:8]}"
        project_root = self.directory / project_id
        project_root.mkdir()
        template_root = ROOT / "hosting/templates/full-app"
        for relative_path in (
            "compose.yml",
            "Dockerfile",
            ".dockerignore",
            "app/server.mjs",
        ):
            destination = project_root / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text((template_root / relative_path).read_text())
        env_file = project_root / ".env"
        env_file.write_text(f"PROJECT_ID={project_id}\n")
        env_file.chmod(0o600)
        registry_path = self.directory / "projects.json"
        registry_path.write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "id": project_id,
                            "type": "full-app",
                            "hostname": f"{project_id}.localhost",
                            "directory": project_id,
                            "compose_file": "compose.yml",
                            "entry_service": "app",
                            "entry_port": 8080,
                        }
                    ]
                }
            )
        )
        result = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "registry",
                "validate",
                "--registry",
                str(registry_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("postgres_password", result.stderr)
        self.assertIn("does not exist", result.stderr)

    def test_project_secrets_are_excluded_from_git_and_docker_build_contexts(self):
        template_dockerignore = (
            ROOT / "hosting/templates/full-app/.dockerignore"
        ).read_text()
        self.assertIn("secrets/", template_dockerignore)
        self.assertIn(".env", template_dockerignore)
        gitignore_result = subprocess.run(
            [
                "git",
                "check-ignore",
                "-q",
                "projects/example-app/secrets/postgres_password",
            ],
            cwd=ROOT / "hosting",
            check=False,
        )
        self.assertEqual(gitignore_result.returncode, 0)

    def test_routes_target_only_registered_hosts_and_reject_unknown_http_hosts(self):
        output = self.directory / "Caddyfile"
        result = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "routes",
                "render",
                "--registry",
                str(self.registry),
                "--output",
                str(output),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        caddyfile = output.read_text()
        self.assertIn("app.example.test {", caddyfile)
        self.assertIn("reverse_proxy hosting-sample-app:80", caddyfile)
        self.assertIn(':80 {\n    respond "Unknown host" 404\n}', caddyfile)
        self.assertNotIn("*.", caddyfile)

    def test_shared_edge_publishes_only_http_https_and_persists_tls_state(self):
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                "hosting-edge-test",
                "-f",
                str(ROOT / "hosting/compose.yml"),
                "config",
                "--format",
                "json",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        configuration = json.loads(result.stdout)
        services = configuration["services"]
        self.assertEqual(list(services), ["edge"])
        self.assertEqual(
            {port["target"] for port in services["edge"]["ports"]},
            {80, 443},
        )
        self.assertEqual(
            set(configuration["volumes"]),
            {"edge_data", "edge_config"},
        )

    def test_caddy_local_tls_authority_survives_container_recreation(self):
        suffix = uuid4().hex[:8]
        data_volume = f"hosting-test-{suffix}-data"
        config_volume = f"hosting-test-{suffix}-config"
        caddyfile = self.directory / "persistent-Caddyfile"
        caddyfile.write_text(
            "persist.localhost {\n"
            "    tls internal\n"
            '    respond "persistent TLS state"\n'
            "}\n"
        )
        containers = [
            f"hosting-test-{suffix}-first",
            f"hosting-test-{suffix}-second",
        ]

        def start_caddy(container):
            self.run_checked(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    container,
                    "--volume",
                    f"{data_volume}:/data",
                    "--volume",
                    f"{config_volume}:/config",
                    "--volume",
                    f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                    "caddy:2-alpine",
                ]
            )
            root_certificate = "/data/caddy/pki/authorities/local/root.crt"
            for _ in range(40):
                result = subprocess.run(
                    ["docker", "exec", container, "test", "-f", root_certificate],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0:
                    fingerprint = subprocess.run(
                        ["docker", "exec", container, "sha256sum", root_certificate],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(fingerprint.returncode, 0, fingerprint.stderr)
                    return fingerprint.stdout.split()[0]
                time.sleep(0.25)
            self.fail(f"Caddy did not create its local TLS authority in {container}.")

        try:
            self.run_checked(["docker", "volume", "create", data_volume])
            self.run_checked(["docker", "volume", "create", config_volume])
            first_fingerprint = start_caddy(containers[0])
            self.run_checked(["docker", "rm", "-f", containers[0]])
            second_fingerprint = start_caddy(containers[1])
            self.assertEqual(second_fingerprint, first_fingerprint)
        finally:
            subprocess.run(
                ["docker", "rm", "-f", *containers],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                ["docker", "volume", "rm", data_volume, config_volume],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_operator_guide_documents_dns_tls_and_unknown_hosts(self):
        guide = (ROOT / "hosting/README.md").read_text()

        for expected in (
            "docker network create hosting_ingress",
            "docker compose -p hosting-edge -f hosting/compose.yml up -d",
            "python3 hosting/hostctl.py registry validate",
            "python3 hosting/hostctl.py routes apply",
            "Unknown HTTP hostnames receive 404",
            "ports 80/TCP and 443/TCP",
            "publicly trusted certificates automatically",
            "reachability must be verified on the actual",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, guide)

    def test_local_development_setup_still_uses_the_root_compose_stack(self):
        result = subprocess.run(
            ["make", "-n", "setup"],
            cwd=ROOT / "bucefalogol",
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in (
            "docker compose build",
            "docker compose run --rm --no-deps backend composer install",
            "docker compose run --rm --no-deps frontend npm ci",
            "docker compose up -d",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, result.stdout)
        self.assertNotIn("hosting/", result.stdout)

    def test_operator_guide_documents_project_prerequisites_and_onboarding(self):
        guide = (ROOT / "hosting/README.md").read_text()

        for expected in (
            "public_dir",
            "hosting-<project-id>",
            "hosting/templates/static",
            "hosting/templates/full-app",
            "validation_env_file",
            "hosting/projects/bucefalogol/.env.example",
            "doctrine:migrations:migrate",
            "python3 hosting/tests/test_multi_project_hosting.py",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, guide)

    def test_operator_guide_documents_safe_lifecycle_and_project_data(self):
        guide = (ROOT / "hosting/README.md").read_text()

        for expected in (
            "project update <project-id>",
            "project stop example-app",
            "project remove example-app",
            "pg_dump --format=custom",
            "pg_restore --no-owner --no-acl",
            "preserve named volumes",
            "project remove example-app --delete-data",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, guide)

    def test_bucefalogol_hosted_project_passes_registry_validation(self):
        result = subprocess.run(
            ["python3", str(HOSTCTL), "registry", "validate"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 projects valid", result.stdout)

    def test_bucefalogol_backend_has_project_egress(self):
        environment = os.environ.copy()
        environment.update({
            "PROJECT_ID": "bucefalogol",
            "APP_DOMAIN": "production.example.test",
            "APP_SECRET": "test-secret",
            "DATABASE_URL": "postgresql://test:test@db:5432/test",
            "JWT_PASSPHRASE": "test-passphrase",
            "JWT_PRIVATE_KEY_FILE": "/tmp/test-jwt-private.pem",
            "JWT_PUBLIC_KEY_FILE": "/tmp/test-jwt-public.pem",
            "POSTGRES_PASSWORD": "test-password",
            "MAILER_DSN": "smtp://test:test@example.test:587",
            "MAILER_FROM": "test@example.test",
            "FRONTEND_BASE_URL": "https://production.example.test",
        })
        result = subprocess.run(
            [
                "docker", "compose", "-f",
                str(ROOT / "hosting/projects/bucefalogol/compose.yml"),
                "config", "--format", "json",
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        configuration = json.loads(result.stdout)
        services = configuration["services"]
        self.assertIn("private", services["backend"]["networks"])
        self.assertTrue(configuration["networks"]["private"]["internal"])
        self.assertIn("egress", services["backend"]["networks"])
        self.assertFalse(configuration["networks"]["egress"].get("internal", False))
        for service in ("db", "nginx", "frontend"):
            self.assertNotIn("egress", services[service]["networks"])

    def test_routes_validate_caddy_configuration_before_apply_is_available(self):
        result = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "routes",
                "validate",
                "--registry",
                str(self.registry),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Proxy configuration is valid", result.stdout)

    def test_routes_apply_validates_before_reloading_edge(self):
        events = self.directory / "docker-events.log"
        docker_stub = self.make_docker_stub()
        output = self.directory / "live-Caddyfile"
        output.write_text(':80 {\n    respond "old routes" 404\n}\n')
        environment = os.environ.copy()
        environment["PATH"] = f"{docker_stub.parent}:{environment['PATH']}"
        environment["DOCKER_EVENTS"] = str(events)

        result = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "routes",
                "apply",
                "--registry",
                str(self.registry),
                "--output",
                str(output),
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        docker_events = events.read_text().splitlines()
        self.assertEqual(len(docker_events), 4)
        self.assertIn("run --rm", docker_events[1])
        self.assertIn("inspect --format", docker_events[2])
        self.assertIn("exec hosting-edge caddy reload", docker_events[3])
        self.assertIn("reverse_proxy hosting-sample-app:80", output.read_text())

    def test_routes_apply_does_not_reload_or_replace_config_when_validation_fails(self):
        events = self.directory / "docker-events.log"
        docker_stub = self.make_docker_stub()
        output = self.directory / "live-Caddyfile"
        old_config = ':80 {\n    respond "old routes" 404\n}\n'
        output.write_text(old_config)
        environment = os.environ.copy()
        environment["PATH"] = f"{docker_stub.parent}:{environment['PATH']}"
        environment["DOCKER_EVENTS"] = str(events)
        environment["FAIL_CADDY_VALIDATE"] = "1"

        result = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "routes",
                "apply",
                "--registry",
                str(self.registry),
                "--output",
                str(output),
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Proxy configuration is invalid", result.stderr)
        self.assertEqual(output.read_text(), old_config)
        self.assertNotIn("exec hosting-edge caddy reload", events.read_text())

    def test_local_https_routing_redirects_and_rejects_unknown_hosts(self):
        project_id = f"hosting-route-{uuid4().hex[:8]}"
        network = f"{project_id}-network"
        api_container = f"{project_id}-api"
        proxy_container = f"{project_id}-proxy"
        hostname = "sample-app.localhost"
        http_port = self.available_port()
        https_port = self.available_port()
        self.write_registry(
            [
                {
                    "id": "sample-app",
                    "type": "full-app",
                    "hostname": hostname,
                    "directory": ".",
                    "compose_file": "compose.yml",
                    "entry_service": "edge",
                    "entry_port": 8080,
                }
            ]
        )

        with tempfile.TemporaryDirectory(
            prefix="bucefalogol-caddy-routing-"
        ) as directory:
            caddyfile_path = Path(directory) / "Caddyfile"
            rendered = subprocess.run(
                [
                    "python3",
                    str(HOSTCTL),
                    "routes",
                    "render",
                    "--registry",
                    str(self.registry),
                    "--output",
                    str(caddyfile_path),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            caddyfile = caddyfile_path.read_text()
            caddyfile = re.sub(
                rf"(?m)^{re.escape(hostname)} \{{$",
                f"{hostname} {{\n    tls internal",
                caddyfile,
                count=1,
            )
            caddyfile = caddyfile.replace(
                f"https://{hostname}{{uri}}",
                f"https://{hostname}:{https_port}{{uri}}",
                1,
            )
            caddyfile_path.write_text(caddyfile)
            try:
                self.run_checked(["docker", "network", "create", network])
                self.run_checked(
                    [
                        "docker",
                        "run",
                        "--detach",
                        "--name",
                        api_container,
                        "--network",
                        network,
                        "--network-alias",
                        "hosting-sample-app",
                        "node:24-alpine",
                        "node",
                        "-e",
                        "require('node:http').createServer((req, res) => { res.writeHead(200, {'Content-Type': 'application/json'}); res.end(JSON.stringify({source: 'sample-app', path: req.url})); }).listen(8080, '0.0.0.0')",
                    ]
                )
                self.run_checked(
                    [
                        "docker",
                        "run",
                        "--detach",
                        "--name",
                        proxy_container,
                        "--network",
                        network,
                        "--publish",
                        f"127.0.0.1:{http_port}:80",
                        "--publish",
                        f"127.0.0.1:{https_port}:443",
                        "--volume",
                        f"{caddyfile_path}:/etc/caddy/Caddyfile:ro",
                        "caddy:2-alpine",
                    ]
                )

                ssl_context = ssl._create_unverified_context()
                opener = request.build_opener(
                    request.HTTPSHandler(context=ssl_context),
                    NoRedirectHandler(),
                )
                api_response = None
                last_error = None
                for _ in range(40):
                    try:
                        with opener.open(
                            f"https://{hostname}:{https_port}/health",
                            timeout=5,
                        ) as response:
                            api_response = (
                                response.status,
                                response.headers,
                                response.read(),
                            )
                        break
                    except (error.URLError, TimeoutError, ConnectionError) as caught:
                        last_error = str(caught)
                        time.sleep(0.5)
                self.assertIsNotNone(
                    api_response,
                    f"Configured hostname did not become available: {last_error}",
                )
                self.assertEqual(api_response[0], 200, api_response[2])
                self.assertEqual(
                    json.loads(api_response[2]),
                    {"source": "sample-app", "path": "/health"},
                )

                http_response = self.read_url(
                    f"http://127.0.0.1:{http_port}/account?from=http",
                    hostname,
                    ssl_context,
                    secure=False,
                )
                self.assertEqual(http_response[0], 308, http_response[2])
                self.assertEqual(
                    http_response[1].get("Location"),
                    f"https://{hostname}:{https_port}/account?from=http",
                )

                unknown_http = self.read_url(
                    f"http://127.0.0.1:{http_port}/",
                    "unknown.localhost",
                    ssl_context,
                    secure=False,
                )
                self.assertEqual(unknown_http[0], 404, unknown_http[2])
                self.assertNotIn(b"sample-app", unknown_http[2])

                try:
                    unknown_https = self.read_url(
                        f"https://unknown.localhost:{https_port}/",
                        "unknown.localhost",
                        ssl_context,
                    )
                except (error.URLError, TimeoutError, ConnectionError, ssl.SSLError):
                    unknown_https = None
                if unknown_https is not None:
                    self.assertGreaterEqual(unknown_https[0], 400)
                    self.assertNotIn(b"sample-app", unknown_https[2])
            finally:
                subprocess.run(
                    ["docker", "rm", "-f", proxy_container, api_container],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                subprocess.run(
                    ["docker", "network", "rm", network],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_static_template_serves_page_and_asset_without_publishing_ports(self):
        suffix = uuid4().hex[:8]
        project_id = f"static-{suffix}"
        hostname = f"{project_id}.localhost"
        project_root = self.directory / project_id
        public_dir = project_root / "public"
        (public_dir / "assets").mkdir(parents=True)
        (public_dir / "index.html").write_text(
            "<!doctype html><title>Static hosting test</title>\n"
        )
        (public_dir / "assets/site.css").write_text("body { color: green; }\n")
        (project_root / "compose.yml").write_text(
            (ROOT / "hosting/templates/static/compose.yml").read_text()
        )
        env_file = project_root / ".env"
        env_file.write_text(f"PROJECT_ID={project_id}\n")
        env_file.chmod(0o600)
        compose = [
            "docker",
            "compose",
            "-p",
            project_id,
            "--project-directory",
            str(project_root),
            "-f",
            str(project_root / "compose.yml"),
            "--env-file",
            str(env_file),
        ]
        configuration = subprocess.run(
            compose + ["config", "--format", "json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(configuration.returncode, 0, configuration.stderr)
        self.assertFalse(
            json.loads(configuration.stdout)["services"]["web"].get("ports")
        )

        registry_path = self.directory / f"{project_id}.json"
        registry_path.write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "id": project_id,
                            "type": "static",
                            "hostname": hostname,
                            "directory": project_id,
                            "compose_file": "compose.yml",
                            "entry_service": "web",
                        }
                    ]
                }
            )
        )
        caddyfile_path = self.directory / f"{project_id}.Caddyfile"
        rendered = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "routes",
                "render",
                "--registry",
                str(registry_path),
                "--output",
                str(caddyfile_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        caddyfile = caddyfile_path.read_text()
        caddyfile = re.sub(
            rf"(?m)^{re.escape(hostname)} \{{$",
            f"{hostname} {{\n    tls internal",
            caddyfile,
            count=1,
        )
        http_port = self.available_port()
        https_port = self.available_port()
        caddyfile = caddyfile.replace(
            f"https://{hostname}{{uri}}",
            f"https://{hostname}:{https_port}{{uri}}",
            1,
        )
        caddyfile_path.write_text(caddyfile)
        caddy_container = f"{project_id}-edge"
        network_created = False

        try:
            inspect_network = subprocess.run(
                ["docker", "network", "inspect", "hosting_ingress"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if inspect_network.returncode:
                self.run_checked(["docker", "network", "create", "hosting_ingress"])
                network_created = True
            self.run_checked(
                compose + ["up", "-d", "--wait", "--wait-timeout", "90"]
            )
            self.run_checked(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    caddy_container,
                    "--network",
                    "hosting_ingress",
                    "--publish",
                    f"127.0.0.1:{http_port}:80",
                    "--publish",
                    f"127.0.0.1:{https_port}:443",
                    "--volume",
                    f"{caddyfile_path}:/etc/caddy/Caddyfile:ro",
                    "caddy:2-alpine",
                ]
            )

            ssl_context = ssl._create_unverified_context()
            page = None
            last_error = None
            for _ in range(40):
                try:
                    page = self.read_url(
                        f"https://{hostname}:{https_port}/",
                        hostname,
                        ssl_context,
                    )
                    break
                except (error.URLError, TimeoutError, ConnectionError) as caught:
                    last_error = str(caught)
                    time.sleep(0.5)
            self.assertIsNotNone(
                page,
                f"Static project did not become available: {last_error}",
            )
            self.assertEqual(page[0], 200, page[2])
            self.assertIn(b"Static hosting test", page[2])
            asset = self.read_url(
                f"https://{hostname}:{https_port}/assets/site.css",
                hostname,
                ssl_context,
            )
            self.assertEqual(asset[0], 200, asset[2])
            self.assertEqual(asset[2], b"body { color: green; }\n")
        finally:
            subprocess.run(
                ["docker", "rm", "-f", caddy_container],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                compose + ["down", "--remove-orphans"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if network_created:
                subprocess.run(
                    ["docker", "network", "rm", "hosting_ingress"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_static_and_full_app_projects_run_and_change_independently(self):
        suffix = uuid4().hex[:8]
        static_id = f"it-static-{suffix}"
        full_id = f"it-full-{suffix}"
        static_host = f"{static_id}.localhost"
        full_host = f"{full_id}.localhost"
        static_dir = self.directory / static_id
        full_dir = self.directory / full_id
        public_dir = static_dir / "public"
        (public_dir / "assets").mkdir(parents=True)
        (public_dir / "index.html").write_text("<h1>Static release one</h1>\n")
        (public_dir / "assets/site.css").write_text("body { color: green; }\n")
        (static_dir / "compose.yml").write_text(
            (ROOT / "hosting/templates/static/compose.yml").read_text()
        )
        (static_dir / ".env").write_text(f"PROJECT_ID={static_id}\n")
        static_compose = [
            "docker",
            "compose",
            "-p",
            static_id,
            "--project-directory",
            str(static_dir),
            "--env-file",
            str(static_dir / ".env"),
            "-f",
            str(static_dir / "compose.yml"),
        ]

        full_dir.mkdir()
        template_root = ROOT / "hosting/templates/full-app"
        for relative_path in (
            "compose.yml",
            "Dockerfile",
            ".dockerignore",
            "app/server.mjs",
        ):
            destination = full_dir / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text((template_root / relative_path).read_text())
        secrets_dir = full_dir / "secrets"
        secrets_dir.mkdir()
        password_file = secrets_dir / "postgres_password"
        password_file.write_text(uuid4().hex + uuid4().hex + "\n")
        password_file.chmod(0o600)
        (full_dir / ".env").write_text(f"PROJECT_ID={full_id}\n")
        full_compose = [
            "docker",
            "compose",
            "-p",
            full_id,
            "--project-directory",
            str(full_dir),
            "--env-file",
            str(full_dir / ".env"),
            "-f",
            str(full_dir / "compose.yml"),
        ]

        registry_path = self.directory / "integrated-projects.json"
        registered_projects = [
            {
                "id": static_id,
                "type": "static",
                "hostname": static_host,
                "directory": static_id,
                "compose_file": "compose.yml",
                "entry_service": "web",
            },
            {
                "id": full_id,
                "type": "full-app",
                "hostname": full_host,
                "directory": full_id,
                "compose_file": "compose.yml",
                "entry_service": "app",
                "entry_port": 8080,
            },
        ]
        registry_path.write_text(json.dumps({"projects": registered_projects}))
        caddyfile_path = self.directory / "integrated-Caddyfile"
        http_port = self.available_port()
        https_port = self.available_port()
        caddy_container = f"{static_id}-edge"
        network_created = False

        def prepare_local_tls_config(hostnames):
            caddyfile = caddyfile_path.read_text()
            for hostname in hostnames:
                caddyfile = re.sub(
                    rf"(?m)^{re.escape(hostname)} \{{$",
                    f"{hostname} {{\n    tls internal",
                    caddyfile,
                    count=1,
                )
                caddyfile = caddyfile.replace(
                    f"https://{hostname}{{uri}}",
                    f"https://{hostname}:{https_port}{{uri}}",
                    1,
                )
            caddyfile_path.write_text(caddyfile)

        try:
            inspect_network = subprocess.run(
                ["docker", "network", "inspect", "hosting_ingress"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if inspect_network.returncode:
                self.run_checked(["docker", "network", "create", "hosting_ingress"])
                network_created = True
            self.run_checked(
                static_compose + ["up", "-d", "--wait", "--wait-timeout", "90"]
            )
            self.run_checked(
                full_compose
                + ["up", "-d", "--build", "--wait", "--wait-timeout", "120"]
            )
            validation = subprocess.run(
                [
                    "python3",
                    str(HOSTCTL),
                    "registry",
                    "validate",
                    "--registry",
                    str(registry_path),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(validation.returncode, 0, validation.stderr)
            rendered = subprocess.run(
                [
                    "python3",
                    str(HOSTCTL),
                    "routes",
                    "render",
                    "--registry",
                    str(registry_path),
                    "--output",
                    str(caddyfile_path),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            prepare_local_tls_config([static_host, full_host])
            self.run_checked(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    caddy_container,
                    "--network",
                    "hosting_ingress",
                    "--publish",
                    f"127.0.0.1:{http_port}:80",
                    "--publish",
                    f"127.0.0.1:{https_port}:443",
                    "--volume",
                    f"{caddyfile_path}:/etc/caddy/Caddyfile:ro",
                    "caddy:2-alpine",
                ]
            )

            ssl_context = ssl._create_unverified_context()
            static_page = None
            full_page = None
            last_error = None
            for _ in range(40):
                try:
                    static_page = self.read_url(
                        f"https://{static_host}:{https_port}/",
                        static_host,
                        ssl_context,
                    )
                    full_page = self.read_url(
                        f"https://{full_host}:{https_port}/status",
                        full_host,
                        ssl_context,
                    )
                    break
                except (error.URLError, TimeoutError, ConnectionError) as caught:
                    last_error = str(caught)
                    time.sleep(0.5)
            self.assertIsNotNone(
                static_page,
                f"Static project did not become available: {last_error}",
            )
            self.assertIsNotNone(
                full_page,
                f"Full application did not become available: {last_error}",
            )
            self.assertEqual(static_page[0], 200, static_page[2])
            self.assertIn(b"Static release one", static_page[2])
            self.assertEqual(full_page[0], 200, full_page[2])
            self.assertEqual(
                json.loads(full_page[2]),
                {"project": full_id, "path": "/status"},
            )

            for hostname in (static_host, full_host):
                redirect = self.read_url(
                    f"http://127.0.0.1:{http_port}/",
                    hostname,
                    ssl_context,
                    secure=False,
                )
                self.assertEqual(redirect[0], 308, redirect[2])
                self.assertEqual(
                    redirect[1].get("Location"),
                    f"https://{hostname}:{https_port}/",
                )

            unknown_http = self.read_url(
                f"http://127.0.0.1:{http_port}/",
                "unknown.localhost",
                ssl_context,
                secure=False,
            )
            self.assertEqual(unknown_http[0], 404, unknown_http[2])
            self.assertNotIn(b"Static release", unknown_http[2])
            self.assertNotIn(full_id.encode(), unknown_http[2])
            can_resolve_database = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "hosting_ingress",
                    "node:24-alpine",
                    "node",
                    "-e",
                    "require('node:dns').lookup('db', error => process.exit(error ? 0 : 1))",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                can_resolve_database.returncode,
                0,
                "The full-app database resolved from shared ingress.",
            )

            (public_dir / "index.html").write_text("<h1>Static release two</h1>\n")
            self.run_checked(static_compose + ["up", "-d"])
            updated_static = self.read_url(
                f"https://{static_host}:{https_port}/",
                static_host,
                ssl_context,
            )
            self.assertIn(b"Static release two", updated_static[2])
            still_running_full = self.read_url(
                f"https://{full_host}:{https_port}/status",
                full_host,
                ssl_context,
            )
            self.assertEqual(still_running_full[0], 200, still_running_full[2])

            registry_document = json.loads(registry_path.read_text())
            registry_document["projects"] = [
                project
                for project in registry_document["projects"]
                if project["id"] != static_id
            ]
            registry_path.write_text(json.dumps(registry_document))
            rendered = subprocess.run(
                [
                    "python3",
                    str(HOSTCTL),
                    "routes",
                    "render",
                    "--registry",
                    str(registry_path),
                    "--output",
                    str(caddyfile_path),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            prepare_local_tls_config([full_host])
            self.run_checked(
                [
                    "docker",
                    "exec",
                    caddy_container,
                    "caddy",
                    "reload",
                    "--config",
                    "/etc/caddy/Caddyfile",
                    "--adapter",
                    "caddyfile",
                ]
            )
            self.run_checked(static_compose + ["down", "--remove-orphans"])
            remaining_full = self.read_url(
                f"https://{full_host}:{https_port}/status",
                full_host,
                ssl_context,
            )
            self.assertEqual(remaining_full[0], 200, remaining_full[2])
            removed_http = self.read_url(
                f"http://127.0.0.1:{http_port}/",
                static_host,
                ssl_context,
                secure=False,
            )
            self.assertEqual(removed_http[0], 404, removed_http[2])
            try:
                removed_https = self.read_url(
                    f"https://{static_host}:{https_port}/",
                    static_host,
                    ssl_context,
                )
            except (error.URLError, TimeoutError, ConnectionError, ssl.SSLError):
                removed_https = None
            if removed_https is not None:
                self.assertGreaterEqual(removed_https[0], 400)
                self.assertNotIn(b"Static release", removed_https[2])
        finally:
            subprocess.run(
                ["docker", "rm", "-f", caddy_container],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                full_compose + ["down", "--remove-orphans", "--volumes"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                static_compose + ["down", "--remove-orphans", "--volumes"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if network_created:
                subprocess.run(
                    ["docker", "network", "rm", "hosting_ingress"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )

    @staticmethod
    def available_port():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    def read_url(self, url, host, ssl_context, *, secure=True):
        headers = {"Host": host}
        request_message = request.Request(url, headers=headers)
        handlers = [NoRedirectHandler()]
        if secure:
            handlers.append(
                request.HTTPSHandler(context=ssl_context)
            )
        opener = request.build_opener(*handlers)
        try:
            with opener.open(request_message, timeout=5) as response:
                return response.status, response.headers, response.read()
        except error.HTTPError as response:
            return response.code, response.headers, response.read()

    def run_checked(self, command):
        result = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{' '.join(command)} failed:\n{result.stdout}{result.stderr}",
        )

    def make_docker_stub(self):
        docker_dir = self.directory / "bin"
        docker_dir.mkdir(exist_ok=True)
        docker_stub = docker_dir / "docker"
        docker_stub.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> \"$DOCKER_EVENTS\"\n"
            "if [ \"$1\" = compose ]; then cat <<'JSON'\n"
            "{\"services\":{\"edge\":{\"networks\":{\"ingress\":{\"aliases\":[\"hosting-sample-app\"]}}},"
            "\"api\":{\"networks\":{\"private\":{}}},"
            "\"database\":{\"networks\":{\"private\":{}}}},"
            "\"networks\":{\"ingress\":{\"name\":\"hosting_ingress\",\"external\":true},"
            "\"private\":{\"internal\":true}}}\n"
            "JSON\n"
            "exit 0; fi\n"
            "if [ \"$1\" = run ] && [ \"${FAIL_CADDY_VALIDATE:-}\" = 1 ]; then "
            "echo 'test Caddy validation failure' >&2; exit 1; fi\n"
            "if [ \"$1\" = inspect ]; then echo true; exit 0; fi\n"
            "exit 0\n"
        )
        docker_stub.chmod(0o755)
        return docker_stub

    def make_lifecycle_fixture(self, bind_source=None):
        projects = []
        for project_id in ("project-one", "project-two"):
            project_dir = self.directory / project_id
            project_dir.mkdir()
            (project_dir / "compose.yml").write_text(
                "services:\n"
                "  web:\n"
                "    image: nginx:alpine\n"
                "    networks:\n"
                "      ingress:\n"
                "        aliases: [hosting-" + project_id + "]\n"
                "networks:\n"
                "  ingress:\n"
                "    name: hosting_ingress\n"
                "    external: true\n"
            )
            projects.append(
                {
                    "id": project_id,
                    "type": "full-app",
                    "hostname": f"{project_id}.example.test",
                    "directory": project_id,
                    "compose_file": "compose.yml",
                    "entry_service": "web",
                }
            )
        lifecycle_registry = self.directory / "lifecycle-projects.json"
        lifecycle_registry.write_text(json.dumps({"projects": projects}))
        events = self.directory / "lifecycle-docker-events.log"
        docker_dir = self.directory / "lifecycle-bin"
        docker_dir.mkdir()
        docker_stub = docker_dir / "docker"
        docker_stub.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> \"$DOCKER_EVENTS\"\n"
            "if [ \"$1\" = compose ]; then\n"
            "  case \"$*\" in *project-two*) alias=hosting-project-two ;; "
            "*) alias=hosting-project-one ;; esac\n"
            "  extra=''\n"
            "  if [ -n \"$BIND_SOURCE\" ]; then extra=\",\\\"volumes\\\":["
            "{\\\"type\\\":\\\"bind\\\",\\\"source\\\":\\\"$BIND_SOURCE\\\","
            "\\\"target\\\":\\\"/run/secrets/example\\\",\\\"read_only\\\":true}]\"; fi\n"
            "  printf '{\"services\":{\"web\":{\"networks\":{\"ingress\":"
            "{\"aliases\":[\"%s\"]}}%s}},\"networks\":{\"ingress\":"
            "{\"name\":\"hosting_ingress\",\"external\":true}}}\\n' "
            "\"$alias\" \"$extra\"\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = inspect ]; then echo true; fi\n"
            "exit 0\n"
        )
        docker_stub.chmod(0o755)
        environment = os.environ.copy()
        environment["PATH"] = f"{docker_dir}:{environment['PATH']}"
        environment["DOCKER_EVENTS"] = str(events)
        environment["BIND_SOURCE"] = str(bind_source) if bind_source else ""
        return lifecycle_registry, events, environment

    def run_lifecycle_command(
        self,
        action,
        project_id,
        extra_args=(),
        bind_source=None,
    ):
        registry, events, environment = self.make_lifecycle_fixture(bind_source)
        routes_output = self.directory / "lifecycle-Caddyfile"
        result = subprocess.run(
            [
                "python3",
                str(HOSTCTL),
                "project",
                action,
                project_id,
                "--registry",
                str(registry),
                "--routes-output",
                str(routes_output),
                *extra_args,
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        return result, events, registry

    def assert_lifecycle_scoped(self, events, project_id, action):
        commands = events.read_text().splitlines()
        lifecycle_commands = [
            command
            for command in commands
            if re.search(r" (up|stop|ps|down)( |$)", command)
        ]
        self.assertEqual(len(lifecycle_commands), 1, commands)
        self.assertIn(f"compose -p {project_id} ", lifecycle_commands[0])
        self.assertRegex(lifecycle_commands[0], rf" {action}( |$)")
        self.assertNotIn("-p project-two ", lifecycle_commands[0])

    def assert_invalid_with(self, expected):
        result = self.validate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, result.stderr)

    def test_valid_static_and_full_app_projects_are_accepted(self):
        self.write_registry(
            [
                {
                    "id": "sample-app",
                    "type": "full-app",
                    "hostname": "app.example.test",
                    "directory": ".",
                    "compose_file": "compose.yml",
                    "entry_service": "edge",
                },
                {
                    "id": "sample-site",
                    "type": "static",
                    "hostname": "site.example.test",
                    "directory": ".",
                    "compose_file": "site-compose.yml",
                    "entry_service": "site",
                },
            ]
        )
        (self.directory / "site-compose.yml").write_text(
            "services:\n"
            "  site:\n"
            "    image: nginx:alpine\n"
            "    networks:\n"
            "      ingress:\n"
            "        aliases: [hosting-sample-site]\n"
            "networks:\n"
            "  ingress:\n"
            "    name: hosting_ingress\n"
            "    external: true\n"
        )

        result = self.validate()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 projects valid", result.stdout)

    def test_invalid_project_identifier_is_rejected_with_actionable_error(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        project["id"] = "../sample"
        self.write_registry([project])

        self.assert_invalid_with("projects[0].id")

    def test_project_deploy_only_targets_selected_project(self):
        result, events, _ = self.run_lifecycle_command("deploy", "project-one")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_lifecycle_scoped(events, "project-one", "up")

    def test_project_deploy_fails_visibly_when_runtime_secret_mount_is_missing(self):
        missing_secret = self.directory / "secrets/missing-key.pem"
        result, events, _ = self.run_lifecycle_command(
            "deploy",
            "project-one",
            bind_source=missing_secret,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(missing_secret), result.stderr)
        self.assertIn("does not exist", result.stderr)
        self.assertFalse(
            any(
                re.search(r" (up|down|stop)( |$)", event)
                for event in events.read_text().splitlines()
            )
        )

    def test_project_update_only_targets_selected_project(self):
        result, events, _ = self.run_lifecycle_command("update", "project-one")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_lifecycle_scoped(events, "project-one", "up")

    def test_project_inspect_only_targets_selected_project(self):
        result, events, _ = self.run_lifecycle_command("inspect", "project-one")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_lifecycle_scoped(events, "project-one", "ps")

    def test_project_stop_only_targets_selected_project(self):
        result, events, _ = self.run_lifecycle_command("stop", "project-one")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_lifecycle_scoped(events, "project-one", "stop")

    def test_project_remove_only_targets_selected_project_and_preserves_registry_peer(self):
        result, events, registry = self.run_lifecycle_command("remove", "project-one")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_lifecycle_scoped(events, "project-one", "down")
        remove_command = next(
            command
            for command in events.read_text().splitlines()
            if re.search(r" down( |$)", command)
        )
        self.assertNotIn("--volumes", remove_command)
        routes = (self.directory / "lifecycle-Caddyfile").read_text()
        self.assertIn("project-two.example.test", routes)
        self.assertNotIn("project-one.example.test", routes)
        projects = json.loads(registry.read_text())["projects"]
        self.assertEqual([project["id"] for project in projects], ["project-two"])

    def test_project_remove_deletes_data_only_when_explicitly_requested(self):
        result, events, _ = self.run_lifecycle_command(
            "remove",
            "project-one",
            ("--delete-data",),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        remove_command = next(
            command
            for command in events.read_text().splitlines()
            if re.search(r" down( |$)", command)
        )
        self.assertIn("--volumes", remove_command)

    def test_validation_env_file_must_stay_inside_project_directory(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        project["validation_env_file"] = "../outside.env"
        self.write_registry([project])

        self.assert_invalid_with("validation_env_file must stay within its project directory")

    def test_validation_env_file_must_exist(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        project["validation_env_file"] = "missing.env"
        self.write_registry([project])

        self.assert_invalid_with("validation_env_file does not exist")

    def test_unsupported_project_type_is_rejected(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        project["type"] = "unknown"
        self.write_registry([project])

        self.assert_invalid_with("projects[0].type")

    def test_missing_hostname_is_rejected(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        del project["hostname"]
        self.write_registry([project])

        self.assert_invalid_with("projects[0].hostname")

    def test_duplicate_hostnames_are_rejected_case_insensitively(self):
        first = json.loads(self.registry.read_text())["projects"][0]
        second = dict(first, id="other-app", hostname="APP.EXAMPLE.TEST")
        self.write_registry([first, second])

        self.assert_invalid_with("duplicates hostname")

    def test_invalid_public_entry_service_reference_is_rejected(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        project["entry_service"] = "missing"
        self.write_registry([project])

        self.assert_invalid_with("entry_service")

    def test_static_project_without_published_index_is_rejected(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        project["type"] = "static"
        project["entry_service"] = "site"
        (self.directory / "public/index.html").unlink()

        self.write_registry([project])

        self.assert_invalid_with("public_dir")

    def test_entry_service_not_connected_to_shared_ingress_is_rejected(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        self.compose_file.write_text(
            "services:\n"
            "  edge:\n"
            "    image: nginx:alpine\n"
            "    networks: [private]\n"
            "networks:\n"
            "  private:\n"
            "    internal: true\n"
        )

        self.write_registry([project])

        self.assert_invalid_with("hosting_ingress")

    def test_entry_service_without_edge_dns_alias_is_rejected(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        self.compose_file.write_text(
            "services:\n"
            "  edge:\n"
            "    image: nginx:alpine\n"
            "    networks:\n"
            "      ingress:\n"
            "        aliases: [wrong-entry]\n"
            "networks:\n"
            "  ingress:\n"
            "    name: hosting_ingress\n"
            "    external: true\n"
        )

        self.write_registry([project])

        self.assert_invalid_with("hosting-sample-app")

    def test_internal_services_must_not_join_shared_ingress(self):
        project = json.loads(self.registry.read_text())["projects"][0]
        self.compose_file.write_text(
            "services:\n"
            "  edge:\n"
            "    image: nginx:alpine\n"
            "    networks:\n"
            "      ingress:\n"
            "        aliases: [hosting-sample-app]\n"
            "  database:\n"
            "    image: postgres:16\n"
            "    networks: [ingress, private]\n"
            "networks:\n"
            "  ingress:\n"
            "    name: hosting_ingress\n"
            "    external: true\n"
            "  private:\n"
            "    internal: true\n"
        )

        self.write_registry([project])

        self.assert_invalid_with("only the configured entry_service is public")


if __name__ == "__main__":
    unittest.main()
