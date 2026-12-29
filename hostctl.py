#!/usr/bin/env python3

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
SERVICE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
DNS_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
SUPPORTED_PROJECT_TYPES = {"static", "full-app"}
DEFAULT_REGISTRY = Path(__file__).with_name("projects.json")
DEFAULT_CADDYFILE = Path(__file__).parent / "caddy" / "Caddyfile"
CADDY_IMAGE = "caddy:2-alpine"
EDGE_CONTAINER = "hosting-edge"


class RegistryError(Exception):
    pass


def load_registry(registry_path):
    try:
        registry = json.loads(registry_path.read_text())
    except OSError as error:
        raise RegistryError(f"Cannot read registry {registry_path}: {error}") from error
    except json.JSONDecodeError as error:
        raise RegistryError(
            f"Registry {registry_path} is not valid JSON at line {error.lineno}, "
            f"column {error.colno}: {error.msg}"
        ) from error
    if not isinstance(registry, dict) or not isinstance(registry.get("projects"), list):
        raise RegistryError(
            "Registry must be a JSON object with a 'projects' array."
        )
    return registry["projects"]


def validate_hostname(hostname):
    if not isinstance(hostname, str) or not hostname:
        return "must be a non-empty DNS hostname"
    if len(hostname) > 253:
        return "must be at most 253 characters"
    hostname = hostname.lower()
    if hostname.endswith(".") or "*" in hostname:
        return "must be a concrete hostname without a wildcard or trailing dot"
    try:
        ipaddress.ip_address(hostname)
        return "must be a DNS hostname, not an IP address"
    except ValueError:
        pass
    labels = hostname.split(".")
    if len(labels) < 2 or any(not DNS_LABEL_PATTERN.fullmatch(label) for label in labels):
        return "must contain valid lowercase DNS labels separated by dots"
    return None


def safe_relative_path(value, field, errors):
    if not isinstance(value, str) or not value:
        errors.append(f"{field} must be a non-empty relative path.")
        return None
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        errors.append(f"{field} must stay within its project directory.")
        return None
    return path


def project_compose_services(project, project_dir, registry_index, errors):
    compose_path = safe_relative_path(
        project.get("compose_file"),
        f"projects[{registry_index}].compose_file",
        errors,
    )
    if compose_path is None:
        return None, None
    compose_file = (project_dir / compose_path).resolve()
    try:
        compose_file.relative_to(project_dir.resolve())
    except ValueError:
        errors.append(
            f"projects[{registry_index}].compose_file resolves outside its project directory."
        )
        return None, None
    if not compose_file.is_file():
        errors.append(
            f"projects[{registry_index}].compose_file does not exist: {compose_file}"
        )
        return None, None

    command = [
        "docker",
        "compose",
        "--project-directory",
        str(project_dir),
    ]
    validation_env_file = project.get("validation_env_file")
    if validation_env_file is not None:
        validation_env_path = safe_relative_path(
            validation_env_file,
            f"projects[{registry_index}].validation_env_file",
            errors,
        )
        if validation_env_path is None:
            return compose_file, None
        validation_env_path = (project_dir / validation_env_path).resolve()
        try:
            validation_env_path.relative_to(project_dir.resolve())
        except ValueError:
            errors.append(
                f"projects[{registry_index}].validation_env_file resolves outside "
                "its project directory."
            )
            return compose_file, None
        if not validation_env_path.is_file():
            errors.append(
                f"projects[{registry_index}].validation_env_file does not exist: "
                f"{validation_env_path}"
            )
            return compose_file, None
        command.extend(["--env-file", str(validation_env_path)])
    command.extend(
        [
            "-f",
            str(compose_file),
            "config",
            "--format",
            "json",
        ]
    )
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        errors.append(
            f"projects[{registry_index}].compose_file is invalid or cannot be "
            f"resolved by Docker Compose: {detail}"
        )
        return compose_file, {}
    try:
        configuration = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        errors.append(
            f"projects[{registry_index}].compose_file produced invalid JSON from "
            f"Docker Compose: {error}"
        )
        return compose_file, {}
    services = configuration.get("services")
    if not isinstance(services, dict):
        errors.append(
            f"projects[{registry_index}].compose_file has no valid services mapping."
        )
        return compose_file, {}
    return compose_file, configuration


def validate_project_compose(
    project,
    project_dir,
    index,
    configuration,
    entry_service,
    errors,
):
    prefix = f"projects[{index}]"
    services = configuration.get("services", {})
    if entry_service not in services:
        errors.append(
            f"{prefix}.entry_service '{entry_service}' is not declared in "
            f"{project.get('compose_file')}; choose a service listed by "
            "'docker compose config --services'."
        )
        return

    secrets = configuration.get("secrets", {})
    if isinstance(secrets, dict):
        for secret_name, secret in secrets.items():
            if not isinstance(secret, dict):
                continue
            secret_file_value = secret.get("file")
            if not secret_file_value:
                continue
            if not isinstance(secret_file_value, str):
                errors.append(
                    f"{prefix}.compose_file secret '{secret_name}' has an invalid "
                    "file path."
                )
                continue
            secret_file = Path(secret_file_value).resolve()
            try:
                secret_file.relative_to(project_dir.resolve())
            except ValueError:
                errors.append(
                    f"{prefix}.compose_file secret '{secret_name}' file must stay "
                    "within its project directory."
                )
                continue
            if not secret_file.is_file():
                errors.append(
                    f"{prefix}.compose_file secret '{secret_name}' file does not "
                    f"exist: {secret_file}"
                )
    else:
        errors.append(f"{prefix}.compose_file has an invalid secrets mapping.")

    for service_name, service in services.items():
        if service.get("ports"):
            errors.append(
                f"{prefix}.compose_file service '{service_name}' publishes host "
                "ports; only the shared edge may publish host ports."
            )

    service_config = services[entry_service]
    service_networks = service_config.get("networks", {})
    if not isinstance(service_networks, dict):
        service_networks = {}
    networks = configuration.get("networks", {})
    ingress_names = {
        name
        for name, network in networks.items()
        if name == "hosting_ingress"
        or (
            isinstance(network, dict)
            and network.get("name") == "hosting_ingress"
        )
    }
    attached_ingress = next(
        (name for name in ingress_names if name in service_networks),
        None,
    )
    expected_alias = f"hosting-{project.get('id')}"
    if attached_ingress is None:
        errors.append(
            f"{prefix}.entry_service '{entry_service}' must join the external "
            "hosting_ingress network."
        )
        return
    aliases = service_networks[attached_ingress]
    if not isinstance(aliases, dict):
        aliases = {}
    if expected_alias not in aliases.get("aliases", []):
        errors.append(
            f"{prefix}.entry_service '{entry_service}' must have the "
            f"'{expected_alias}' alias on hosting_ingress so the shared edge "
            "can resolve it."
        )
    for service_name, service in services.items():
        if service_name == entry_service:
            continue
        attached_networks = service.get("networks", {})
        if not isinstance(attached_networks, dict):
            attached_networks = {}
        if any(name in ingress_names for name in attached_networks):
            errors.append(
                f"{prefix}.compose_file service '{service_name}' must not join "
                "hosting_ingress; only the configured entry_service is public."
            )
        private_networks = [
            network_name
            for network_name in attached_networks
            if network_name in networks
            and isinstance(networks[network_name], dict)
            and networks[network_name].get("internal") is True
        ]
        if not private_networks:
            errors.append(
                f"{prefix}.compose_file service '{service_name}' must join a "
                "project-private network configured with internal: true."
            )


def validate_projects(projects, registry_path):
    errors = []
    seen_ids = set()
    seen_hostnames = set()
    validated = []
    registry_dir = registry_path.resolve().parent

    for index, project in enumerate(projects):
        prefix = f"projects[{index}]"
        if not isinstance(project, dict):
            errors.append(f"{prefix} must be a JSON object.")
            continue

        project_id = project.get("id")
        if not isinstance(project_id, str) or not PROJECT_ID_PATTERN.fullmatch(project_id):
            errors.append(
                f"{prefix}.id must be 1-32 lowercase letters, digits, or hyphens, "
                "and cannot start or end with a hyphen."
            )
        elif project_id in seen_ids:
            errors.append(f"{prefix}.id duplicates project identifier '{project_id}'.")
        else:
            seen_ids.add(project_id)

        project_type = project.get("type")
        if not isinstance(project_type, str) or project_type not in SUPPORTED_PROJECT_TYPES:
            errors.append(
                f"{prefix}.type must be one of: {', '.join(sorted(SUPPORTED_PROJECT_TYPES))}."
            )

        hostname = project.get("hostname")
        hostname_error = validate_hostname(hostname)
        if hostname_error:
            errors.append(f"{prefix}.hostname {hostname_error}.")
        else:
            hostname_key = hostname.casefold()
            if hostname_key in seen_hostnames:
                errors.append(
                    f"{prefix}.hostname duplicates hostname '{hostname.lower()}'."
                )
            else:
                seen_hostnames.add(hostname_key)

        entry_service = project.get("entry_service")
        if not isinstance(entry_service, str) or not SERVICE_NAME_PATTERN.fullmatch(
            entry_service
        ):
            errors.append(
                f"{prefix}.entry_service must be a valid Compose service name."
            )

        entry_port = project.get("entry_port", 80)
        if not isinstance(entry_port, int) or isinstance(entry_port, bool) or not 1 <= entry_port <= 65535:
            errors.append(f"{prefix}.entry_port must be an integer from 1 to 65535.")

        project_path = safe_relative_path(
            project.get("directory"),
            f"{prefix}.directory",
            errors,
        )
        if project_path is None:
            continue
        project_dir = (registry_dir / project_path).resolve()
        try:
            project_dir.relative_to(registry_dir)
        except ValueError:
            errors.append(f"{prefix}.directory resolves outside the registry directory.")
            continue
        if not project_dir.is_dir():
            errors.append(f"{prefix}.directory does not exist: {project_dir}")
            continue

        compose_file, configuration = project_compose_services(
            project,
            project_dir,
            index,
            errors,
        )
        if configuration is not None and isinstance(entry_service, str):
            validate_project_compose(
                project,
                project_dir,
                index,
                configuration,
                entry_service,
                errors,
            )
        if project_type == "static":
            public_dir = safe_relative_path(
                project.get("public_dir", "public"),
                f"{prefix}.public_dir",
                errors,
            )
            if public_dir is not None:
                static_root = (project_dir / public_dir).resolve()
                try:
                    static_root.relative_to(project_dir.resolve())
                except ValueError:
                    errors.append(
                        f"{prefix}.public_dir resolves outside its project directory."
                    )
                else:
                    if not (static_root / "index.html").is_file():
                        errors.append(
                            f"{prefix}.public_dir must contain a built index.html "
                            f"file: {static_root}"
                        )
        if compose_file is not None and not any(
            error.startswith(f"{prefix}.") for error in errors
        ):
            validated.append(
                {
                    **project,
                    "hostname": project["hostname"].lower(),
                    "entry_port": entry_port,
                    "project_dir": project_dir,
                    "compose_path": compose_file,
                }
            )

    return validated, errors


def caddyfile_for(projects):
    blocks = [
        "# Generated by hosting/hostctl.py. Edit the project registry instead.",
    ]
    for project in projects:
        hostname = project["hostname"]
        upstream = f"hosting-{project['id']}:{project['entry_port']}"
        blocks.extend(
            (
                "",
                f"http://{hostname} {{",
                f"    redir https://{hostname}{{uri}} 308",
                "}",
                "",
                f"{hostname} {{",
                f"    reverse_proxy {upstream}",
                "}",
            )
        )
    blocks.extend(("", ":80 {", '    respond "Unknown host" 404', "}"))
    return "\n".join(blocks) + "\n"


def validate_caddyfile(caddyfile):
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--mount",
                f"type=bind,src={caddyfile.resolve()},dst=/etc/caddy/Caddyfile,readonly",
                CADDY_IMAGE,
                "caddy",
                "validate",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        return f"Could not run Docker to validate the proxy configuration: {error}"
    if result.returncode:
        return (
            result.stderr.strip()
            or result.stdout.strip()
            or "Caddy rejected the generated configuration."
        )
    return None


def validate_registry(registry_path):
    try:
        projects = load_registry(registry_path)
    except RegistryError as error:
        print(f"Registry error: {error}", file=sys.stderr)
        return 2
    _, errors = validate_projects(projects, registry_path)
    if errors:
        for error in errors:
            print(f"Registry error: {error}", file=sys.stderr)
        return 2
    print(f"Registry valid: {len(projects)} projects valid.")
    return 0


def render_routes(registry_path, output_path):
    try:
        projects = load_registry(registry_path)
    except RegistryError as error:
        print(f"Registry error: {error}", file=sys.stderr)
        return 2
    validated, errors = validate_projects(projects, registry_path)
    if errors:
        for error in errors:
            print(f"Registry error: {error}", file=sys.stderr)
        return 2
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(caddyfile_for(validated))
    print(f"Rendered {len(validated)} hostname routes to {output_path}.")
    return 0


def load_validated_routes(registry_path):
    try:
        projects = load_registry(registry_path)
    except RegistryError as error:
        return None, f"Registry error: {error}"
    validated, errors = validate_projects(projects, registry_path)
    if errors:
        return None, "\n".join(f"Registry error: {error}" for error in errors)
    return caddyfile_for(validated), None


def proxy_validate(registry_path):
    config, error = load_validated_routes(registry_path)
    if error:
        print(error, file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="hosting-caddy-validate-") as directory:
        candidate = Path(directory) / "Caddyfile"
        candidate.write_text(config)
        validation_error = validate_caddyfile(candidate)
    if validation_error:
        print(f"Proxy configuration is invalid:\n{validation_error}", file=sys.stderr)
        return 2
    print("Proxy configuration is valid.")
    return 0


def routes_apply(registry_path, output_path):
    config, error = load_validated_routes(registry_path)
    if error:
        print(error, file=sys.stderr)
        return 2
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            delete=False,
        ) as candidate:
            candidate.write(config)
            temporary_path = Path(candidate.name)

        validation_error = validate_caddyfile(temporary_path)
        if validation_error:
            print(
                f"Proxy configuration is invalid; live routes were not changed:\n"
                f"{validation_error}",
                file=sys.stderr,
            )
            return 2

        previous_config = output_path.read_bytes() if output_path.exists() else None
        os.replace(temporary_path, output_path)
        temporary_path = None

        running = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Running}}",
                EDGE_CONTAINER,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if running.returncode:
            print(f"Routes validated and saved to {output_path}; edge is not running.")
            return 0
        if running.stdout.strip() != "true":
            print(f"Routes validated and saved to {output_path}; edge is not running.")
            return 0

        reload_result = subprocess.run(
            [
                "docker",
                "exec",
                EDGE_CONTAINER,
                "caddy",
                "reload",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if reload_result.returncode:
            if previous_config is None:
                output_path.unlink(missing_ok=True)
            else:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=output_path.parent,
                    prefix=f".{output_path.name}.rollback.",
                    delete=False,
                ) as previous:
                    previous.write(previous_config)
                    rollback_path = Path(previous.name)
                os.replace(rollback_path, output_path)
            detail = reload_result.stderr.strip() or reload_result.stdout.strip()
            print(
                f"Caddy reload failed; previous route configuration was restored:\n{detail}",
                file=sys.stderr,
            )
            return 2
        print(f"Validated and applied routes from {registry_path}.")
        return 0
    except OSError as error:
        print(f"Could not apply routes: {error}", file=sys.stderr)
        return 2
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def compose_command(project):
    command = [
        "docker",
        "compose",
        "-p",
        project["id"],
        "--project-directory",
        str(project["project_dir"]),
    ]
    env_file = project["project_dir"] / ".env"
    if env_file.is_file():
        command.extend(["--env-file", str(env_file)])
    command.extend(["-f", str(project["compose_path"])])
    return command


def validated_project(registry_path, project_id):
    try:
        projects = load_registry(registry_path)
    except RegistryError as error:
        print(f"Registry error: {error}", file=sys.stderr)
        return None
    validated, errors = validate_projects(projects, registry_path)
    if errors:
        for error in errors:
            print(f"Registry error: {error}", file=sys.stderr)
        return None
    project = next(
        (candidate for candidate in validated if candidate["id"] == project_id),
        None,
    )
    if project is None:
        print(
            f"Project '{project_id}' is not registered in {registry_path}.",
            file=sys.stderr,
        )
    return project


def run_project_compose(project, operation, arguments):
    command = compose_command(project) + arguments
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        print(
            f"Could not run '{operation}' for project '{project['id']}': {error}",
            file=sys.stderr,
        )
        return 2
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        print(
            f"Project '{project['id']}' {operation} failed"
            + (f": {detail}" if detail else "."),
            file=sys.stderr,
        )
        return result.returncode
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    elif operation != "inspect":
        print(f"Project '{project['id']}' {operation} completed.")
    return 0


def project_compose(registry_path, project_id, arguments):
    project = validated_project(registry_path, project_id)
    if project is None:
        return 2
    try:
        return subprocess.run(compose_command(project) + arguments, check=False).returncode
    except OSError as error:
        print(f"Could not run Compose for project '{project_id}': {error}", file=sys.stderr)
        return 2


def validate_runtime_mounts(project):
    command = compose_command(project) + ["config", "--format", "json"]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        print(
            f"Could not validate runtime configuration for project "
            f"'{project['id']}': {error}",
            file=sys.stderr,
        )
        return False
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        print(
            f"Runtime configuration for project '{project['id']}' is invalid"
            + (f": {detail}" if detail else "."),
            file=sys.stderr,
        )
        return False
    try:
        configuration = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        print(
            f"Runtime configuration for project '{project['id']}' is invalid "
            f"JSON: {error}",
            file=sys.stderr,
        )
        return False

    services = configuration.get("services", {})
    if not isinstance(services, dict):
        print(
            f"Runtime configuration for project '{project['id']}' has no services "
            "mapping.",
            file=sys.stderr,
        )
        return False
    for service_name, service in services.items():
        if not isinstance(service, dict):
            continue
        for mount in service.get("volumes", []):
            if not isinstance(mount, dict) or mount.get("type") != "bind":
                continue
            source = mount.get("source")
            if not isinstance(source, str) or not source:
                print(
                    f"Project '{project['id']}' service '{service_name}' has a "
                    "bind mount without a valid source path.",
                    file=sys.stderr,
                )
                return False
            if not Path(source).exists():
                print(
                    f"Project '{project['id']}' service '{service_name}' bind "
                    f"mount source does not exist: {source}",
                    file=sys.stderr,
                )
                return False
    return True


def project_lifecycle(
    action,
    project_id,
    registry_path,
    output_path,
    delete_data=False,
):
    project = validated_project(registry_path, project_id)
    if project is None:
        return 2

    if action in {"deploy", "update"}:
        if not validate_runtime_mounts(project):
            return 2
        result = run_project_compose(
            project,
            action,
            ["up", "--detach", "--build"],
        )
        if result:
            return result
        route_result = routes_apply(registry_path, output_path)
        if route_result:
            print(
                f"Project '{project_id}' is running, but its routes were not applied.",
                file=sys.stderr,
            )
        return route_result
    if action == "inspect":
        return run_project_compose(project, action, ["ps", "--all"])
    if action == "stop":
        return run_project_compose(project, action, ["stop"])

    try:
        registry_document = json.loads(registry_path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        print(f"Cannot update registry {registry_path}: {error}", file=sys.stderr)
        return 2
    registry_document["projects"] = [
        registered
        for registered in registry_document["projects"]
        if registered.get("id") != project_id
    ]
    temporary_registry = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=registry_path.parent,
            prefix=f".{registry_path.name}.",
            suffix=".json",
            delete=False,
        ) as candidate:
            json.dump(registry_document, candidate, indent=2)
            candidate.write("\n")
            temporary_registry = Path(candidate.name)

        route_result = routes_apply(temporary_registry, output_path)
        if route_result:
            return route_result

        down_arguments = ["down", "--remove-orphans"]
        if delete_data:
            down_arguments.append("--volumes")
        down_result = run_project_compose(project, "remove", down_arguments)
        if down_result:
            restore_result = routes_apply(registry_path, output_path)
            if restore_result:
                print(
                    f"Project removal failed and the previous routes could not be "
                    f"restored for '{project_id}'.",
                    file=sys.stderr,
                )
            return down_result

        try:
            os.replace(temporary_registry, registry_path)
            temporary_registry = None
        except OSError as error:
            restore_result = routes_apply(registry_path, output_path)
            print(
                f"Project '{project_id}' was stopped, but registry update failed: {error}",
                file=sys.stderr,
            )
            if restore_result:
                print("The previous routes could not be restored.", file=sys.stderr)
            return 2
        return 0
    except OSError as error:
        print(f"Could not remove project '{project_id}': {error}", file=sys.stderr)
        return 2
    finally:
        if temporary_registry is not None:
            temporary_registry.unlink(missing_ok=True)


def make_parser():
    parser = argparse.ArgumentParser(description="Manage shared project hosting.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    registry_parser = subparsers.add_parser("registry")
    registry_subparsers = registry_parser.add_subparsers(
        dest="registry_command",
        required=True,
    )
    validate_parser = registry_subparsers.add_parser("validate")
    validate_parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)

    routes_parser = subparsers.add_parser("routes")
    routes_subparsers = routes_parser.add_subparsers(
        dest="routes_command",
        required=True,
    )
    render_parser = routes_subparsers.add_parser("render")
    render_parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    render_parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_CADDYFILE,
    )
    validate_parser = routes_subparsers.add_parser("validate")
    validate_parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    apply_parser = routes_subparsers.add_parser("apply")
    apply_parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    apply_parser.add_argument("--output", type=Path, default=DEFAULT_CADDYFILE)

    project_parser = subparsers.add_parser("project")
    project_subparsers = project_parser.add_subparsers(
        dest="project_command",
        required=True,
    )
    for action in ("deploy", "update", "inspect", "stop", "remove"):
        action_parser = project_subparsers.add_parser(action)
        action_parser.add_argument("project_id")
        action_parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
        action_parser.add_argument(
            "--routes-output",
            type=Path,
            default=DEFAULT_CADDYFILE,
        )
        if action == "remove":
            action_parser.add_argument("--delete-data", action="store_true")
    compose_parser = project_subparsers.add_parser("compose")
    compose_parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    compose_parser.add_argument("project_id")
    compose_parser.add_argument("compose_args", nargs=argparse.REMAINDER)
    return parser


def main():
    args = make_parser().parse_args()
    if args.command == "registry" and args.registry_command == "validate":
        return validate_registry(args.registry)
    if args.command == "routes" and args.routes_command == "render":
        return render_routes(args.registry, args.output)
    if args.command == "routes" and args.routes_command == "validate":
        return proxy_validate(args.registry)
    if args.command == "routes" and args.routes_command == "apply":
        return routes_apply(args.registry, args.output)
    if args.command == "project" and args.project_command == "compose":
        if not args.compose_args:
            print("A Docker Compose command is required.", file=sys.stderr)
            return 2
        return project_compose(args.registry, args.project_id, args.compose_args)
    if args.command == "project":
        return project_lifecycle(
            args.project_command,
            args.project_id,
            args.registry,
            args.routes_output,
            getattr(args, "delete_data", False),
        )
    raise RegistryError("Unsupported command.")


if __name__ == "__main__":
    sys.exit(main())
