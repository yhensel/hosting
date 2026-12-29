# Shared multi-project hosting

This independent repository contains the shared Caddy edge and operator tool.
Keep the two application repositories and this repository as siblings:

```text
/home/usuario/
  bucefalogol/
  glorious_magra/
  hosting/
```

Replace `/home/usuario` with the actual home directory. Unless otherwise
specified, run the commands below from that directory (`cd "$HOME"`). The
application repositories keep their own development Compose files. Application
data and credentials remain separate from the shared edge and other projects.
The BucefaloGol build expects these sibling directory names; Glorious Magra's
source path can be changed through `GLORIOUS_MAGRA_SOURCE` in its project `.env`.

The registry contains both example projects. Replace the placeholder
`bucefalogol.example.test` with the real hostname and verify the Glorious Magra
hostname before applying routes. Configure DNS for both registered names, or
remove an unready project from the registry until it is ready. `routes apply`
applies every registered route, not just the project most recently deployed.

## Host requirements and network setup

Use a Docker-capable Linux host with Docker Compose v2 and the ability to bind
public TCP ports 80 and 443 and UDP port 443. Only the shared edge publishes
host ports. Project entry services join the external `hosting_ingress` network;
databases and other internal services stay on a project-private network.

Create the shared ingress network once, then start the edge:

```sh
docker network create hosting_ingress
docker compose -p hosting-edge -f hosting/compose.yml config
docker compose -p hosting-edge -f hosting/compose.yml up -d
```

The edge stores Caddy certificates and runtime state in the
`hosting_edge_data` and `hosting_edge_config` named volumes. Do not remove
those volumes during routine edge updates or project lifecycle operations.

## Project registry and hostname routing

Register each project in `hosting/projects.json`. Project identifiers are
unique lowercase letters, digits, or hyphens, 1–32 characters, and cannot
start or end with a hyphen. Project types are `static` and `full-app`.
Hostnames must be valid DNS names and unique across projects; hostname
matching is case-insensitive. `directory` and `compose_file` are paths
relative to the registry and project directory respectively. The entry service
must exist in the project's Compose configuration. `entry_port` defaults to
80 and is the container port served by that HTTP entry service.

Example:

```json
{
  "projects": [
    {
      "id": "sample-site",
      "type": "static",
      "hostname": "site.example.test",
      "directory": "projects/sample-site",
      "compose_file": "compose.yml",
      "entry_service": "web",
      "entry_port": 80
    }
  ]
}
```

## Project prerequisites and onboarding

Every project needs a unique identifier and hostname, a Compose file, and one
HTTP entry service. Do not publish project ports on the host. Connect only the
entry service to `hosting_ingress`, with the registry-derived
`hosting-<project-id>` alias. Connect databases and other private services only
to a project-specific network marked `internal: true`. Use named volumes or
managed host paths for data that must survive container recreation. Keep
runtime environment files and secret files in the project directory on the
host, not in version control or image build contexts.

The BucefaloGol backend also joins a separate project-local outbound network
for football-data.org refreshes; its database and Nginx remain private.

For a static site, copy the template and replace its published files with the
site's build output. The configured `public_dir` (default `public`) must
contain `index.html`; copy the contents of the framework's build output there.
The template's Nginx service mounts that directory read-only and has no host
port:

```sh
mkdir -p hosting/projects/example-site
cp hosting/templates/static/compose.yml hosting/projects/example-site/compose.yml
cp -a hosting/templates/static/public hosting/projects/example-site/
printf 'PROJECT_ID=example-site\n' > hosting/projects/example-site/.env
chmod 600 hosting/projects/example-site/.env
```

For a full application, copy the full-app template and provide an HTTP service
on the configured `entry_port`. The template keeps PostgreSQL on an internal
network, persists it in a named volume, and reads its password from a
project-local secret file:

```sh
mkdir -p hosting/projects/example-app
cp hosting/templates/full-app/compose.yml hosting/projects/example-app/compose.yml
cp hosting/templates/full-app/Dockerfile hosting/projects/example-app/Dockerfile
cp hosting/templates/full-app/.dockerignore hosting/projects/example-app/.dockerignore
cp -a hosting/templates/full-app/app hosting/projects/example-app/
mkdir -m 700 hosting/projects/example-app/secrets
umask 077
openssl rand -hex 32 > hosting/projects/example-app/secrets/postgres_password
printf 'PROJECT_ID=example-app\n' > hosting/projects/example-app/.env
chmod 600 hosting/projects/example-app/.env
```

Add the project to `hosting/projects.json`, using paths relative to the project
directory for `compose_file` and `public_dir`. If Compose interpolation requires
values during validation, set `validation_env_file` to a placeholder-only
environment file inside that project; it is for configuration validation, not
deployment credentials. Then validate, deploy, and update the routes:

```sh
python3 hosting/hostctl.py registry validate
docker compose -p example-app \
  --project-directory hosting/projects/example-app \
  --env-file hosting/projects/example-app/.env \
  -f hosting/projects/example-app/compose.yml up -d --build
python3 hosting/hostctl.py routes apply
```

Create DNS records for the registered hostname and start the shared edge as
described above. Verify the hostname over HTTPS after DNS resolves and Caddy
has obtained its certificate. The static-site and full-app templates are
exercised together with routing and private-service checks by
`python3 hosting/tests/test_multi_project_hosting.py`.

The BucefaloGol example is registered as a full application in
`hosting/projects.json`. On the host, create a private `.env` from
`hosting/projects/bucefalogol/.env.example`, set a real `APP_DOMAIN`, replace
all placeholder credentials, set `MAILER_DSN`, `MAILER_FROM` and
`FRONTEND_BASE_URL`, and provision the JWT key files at the configured host
paths. Use the same hostname for `APP_DOMAIN`, `FRONTEND_BASE_URL`, and the
registry; use the same password in `POSTGRES_PASSWORD` and `DATABASE_URL`.
Do not use the example values for deployment. Validate the
registry, build/start the project, run its Doctrine migrations, and apply the
routes only after the application is ready:

```sh
cp hosting/projects/bucefalogol/.env.example hosting/projects/bucefalogol/.env
chmod 600 hosting/projects/bucefalogol/.env
# Edit .env and provision its JWT key paths before deploying.
python3 hosting/hostctl.py registry validate
docker compose -p bucefalogol \
  --project-directory hosting/projects/bucefalogol \
  --env-file hosting/projects/bucefalogol/.env \
  -f hosting/projects/bucefalogol/compose.yml up -d --build
docker compose -p bucefalogol \
  --project-directory hosting/projects/bucefalogol \
  --env-file hosting/projects/bucefalogol/.env \
  -f hosting/projects/bucefalogol/compose.yml run --rm backend \
  php bin/console doctrine:migrations:migrate --no-interaction
python3 hosting/hostctl.py routes apply
```

This project reuses the production backend, Nginx, and PostgreSQL images; its
SPA frontend is the sole service attached to shared ingress.
Deploy and migrate each application before applying its public routes.

### Glorious Magra

The project is already registered in `hosting/projects.json`. Verify its
hostname, point its DNS record at the VPS, and update `APP_DOMAIN` and
`CORS_ALLOW_ORIGIN` in the environment file to match. Only its frontend joins
the shared ingress network; its backend, database, data, and secrets remain
separate from BucefaloGol.

Create its environment file and JWT key directory:

```sh
cp hosting/projects/glorious-magra/.env.example hosting/projects/glorious-magra/.env
chmod 600 hosting/projects/glorious-magra/.env
sudo install -d -o root -g 33 -m 0750 /etc/glorious-magra/secrets
sudo openssl genpkey -algorithm RSA -aes-256-cbc \
  -out /etc/glorious-magra/secrets/jwt-private.pem
sudo openssl pkey -in /etc/glorious-magra/secrets/jwt-private.pem \
  -pubout -out /etc/glorious-magra/secrets/jwt-public.pem
sudo chgrp 33 /etc/glorious-magra/secrets/jwt-private.pem
sudo chmod 0640 /etc/glorious-magra/secrets/jwt-private.pem
sudo chgrp 33 /etc/glorious-magra/secrets/jwt-public.pem
sudo chmod 0644 /etc/glorious-magra/secrets/jwt-public.pem
```

In the protected `.env`, replace `APP_SECRET` and `POSTGRES_PASSWORD` with
unique values, and set `JWT_PASSPHRASE` to the passphrase entered above.
If the source directory is not a sibling of `hosting`, set
`GLORIOUS_MAGRA_SOURCE` to its absolute path. Then validate, start, migrate,
and apply routes only when all registered projects are ready:

```sh
python3 hosting/hostctl.py registry validate
docker compose -p glorious-magra \
  --project-directory hosting/projects/glorious-magra \
  --env-file hosting/projects/glorious-magra/.env \
  -f hosting/projects/glorious-magra/compose.yml up -d --build
docker compose -p glorious-magra \
  --project-directory hosting/projects/glorious-magra \
  --env-file hosting/projects/glorious-magra/.env \
  -f hosting/projects/glorious-magra/compose.yml run --rm backend \
  php bin/console doctrine:migrations:migrate --no-interaction
python3 hosting/hostctl.py routes apply
```

Verify the frontend and `/api/health` over HTTPS. The browser uses the
same-origin `/api` path, which the frontend proxies to Symfony.

For subsequent releases, first update the source directory configured by
`GLORIOUS_MAGRA_SOURCE` and back up the database as described below. From the
directory containing `hosting/`, use:

```sh
make -C hosting update PROJECT=glorious-magra
make -C hosting migrate PROJECT=glorious-magra  # Only when migrations are needed
make -C hosting status PROJECT=glorious-magra
make -C hosting logs PROJECT=glorious-magra     # Stop following with Ctrl-C
```

Set `PROJECT` to any project ID in `projects.json`, for example `bucefalogol`.
The registry determines the Compose file and project directory. The `migrate`
target is only for projects with a Symfony `backend` service using Doctrine
migrations; other projects need their own migration procedure.

`update` rebuilds and starts the project through Docker Compose; it does not
fetch source changes, run migrations, or apply routes. These Make commands
avoid the lifecycle command's bind-mount check, which can fail when the
operator cannot traverse the root-owned secrets directory. Docker must still be
able to access the secret files. Apply routes separately if the registry
changes, and verify the frontend and `/api/health` after the release.

The update starts the new version before migrations run and may immediately
serve traffic. Use this sequence only when the old and new application versions
and schema changes are compatible during the release; otherwise plan a
maintenance window and an appropriate migration order.

### Optional football synchronization

After migrations, set the provider token and both football refresh flags to
`1` in the protected `hosting/projects/bucefalogol/.env`, then recreate the
backend. Without a cron entry, refresh remains manual. Create the root-only log
and configure log rotation as described in the
[production guide](../bucefalogol/docs/production-deployment.md#optional-host-cron-football-synchronization).
Install the following entry with `sudo crontab -e`, adjusting the absolute paths,
Docker binary, and Compose project name to match this installation:

```cron
* * * * * (date -u; cd /home/usuario && /usr/bin/docker compose -p bucefalogol --project-directory /home/usuario/hosting/projects/bucefalogol --env-file /home/usuario/hosting/projects/bucefalogol/.env -f /home/usuario/hosting/projects/bucefalogol/compose.yml exec -T backend php bin/console app:football:sync --no-interaction) >> /var/log/bucefalogol/football-sync.log 2>&1
```

Do not install both standalone and shared-hosting entries for the same project.
Docker access is privileged. The production guide also covers UTC timing,
delayed data, six-hour warnings, provider limits, failure recovery, log
retention, and removing the entry before rollback or project removal.

Validate the registry before changing routes:

```sh
python3 hosting/hostctl.py registry validate
python3 hosting/hostctl.py routes validate
```

The route generator creates one explicit Caddy site per registered hostname.
Unknown HTTP hostnames receive 404; unknown HTTPS hostnames do not match a
project route and cannot serve another project's content. Apply route changes
with:

```sh
python3 hosting/hostctl.py routes apply
```

`routes apply` validates the candidate Caddyfile before updating the mounted
configuration or reloading a running edge container. If validation or reload
fails, it reports the error and retains the previous configuration. When the
edge is stopped, it validates and saves the routes for the next edge startup.
Do not edit the generated `hosting/caddy/Caddyfile` directly.

## Project lifecycle, rollback, and data

Use the project commands to keep changes scoped to one registered project:

```sh
python3 hosting/hostctl.py project deploy example-app
python3 hosting/hostctl.py project update example-app
python3 hosting/hostctl.py project inspect example-app
python3 hosting/hostctl.py project stop example-app
python3 hosting/hostctl.py project remove example-app
```

`deploy` builds and starts the selected Compose project. `update` rebuilds and
recreates its services, then validates and applies the registered routes.
`inspect` shows only that project's Compose services. `stop` leaves its
registration, route, and data in place; run `deploy` to start it again.
`remove` removes that project's route and Compose resources and unregisters it.
It preserves the project directory, secret files, and named volumes by default;
it does not affect the shared edge or other projects.

Before changing a project, keep a known-good copy of its source and registry
entry and back up its persistent data. To roll back a release, restore the
previous project source/build inputs and registry entry, then run
`python3 hosting/hostctl.py project update <project-id>` to rebuild and apply
the restored route configuration. Verify the app and HTTPS route before
directing users to the release. A route-only registry change can be applied
with `python3 hosting/hostctl.py routes apply`; this validates the candidate
Caddy configuration before reloading the edge.

For PostgreSQL-backed projects, create a private, project-specific custom-format
dump before migrations and releases. Keep backups outside the repository. For
the full-app template, which uses the `db` service and `POSTGRES_*` variables:

```sh
set -eu
umask 077
project_dir=hosting/projects/example-app
backup_dir=/var/backups/example-app
install -d -m 0700 "$backup_dir"
backup="$backup_dir/$(date -u +%Y%m%dT%H%M%SZ).dump"
docker compose -p example-app \
  --project-directory "$project_dir" \
  --env-file "$project_dir/.env" \
  -f "$project_dir/compose.yml" exec -T db sh -ec \
  'pg_dump --format=custom --no-owner --no-acl \
    --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' > "$backup"
test -s "$backup"
docker compose -p example-app \
  --project-directory "$project_dir" \
  --env-file "$project_dir/.env" \
  -f "$project_dir/compose.yml" exec -T db \
  pg_restore --list < "$backup" > /dev/null
```

Restore only into an empty database after starting the selected project's
services. Adjust the service and database commands for projects that do not use
the provided PostgreSQL template:

```sh
docker compose -p example-app \
  --project-directory "$project_dir" \
  --env-file "$project_dir/.env" \
  -f "$project_dir/compose.yml" exec -T db sh -ec \
  'dropdb --if-exists --username="$POSTGRES_USER" "$POSTGRES_DB"
   createdb --username="$POSTGRES_USER" "$POSTGRES_DB"'
docker compose -p example-app \
  --project-directory "$project_dir" \
  --env-file "$project_dir/.env" \
  -f "$project_dir/compose.yml" exec -T db sh -ec \
  'pg_restore --no-owner --no-acl \
    --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' < "$backup"
```

Database dumps do not contain the project's environment file, secret files,
JWT keys, or other host-managed state; back up those independently with
restricted permissions. Test restores before relying on them. Ordinary
`deploy`, `update`, `stop`, and `remove` operations preserve named volumes.
Only pass `--delete-data` when permanently discarding a project's stored data
is intended:

```sh
python3 hosting/hostctl.py project remove example-app --delete-data
```

This explicitly asks Compose to remove that project's volumes and is
irreversible without a separate backup. Never use it for routine updates,
rollbacks, or stops.

## DNS and HTTPS

Create an A record for each registered hostname that points to the host's
public IPv4 address. Configure an AAAA record only if the host has working
public IPv6 connectivity and inbound firewall access. Do not publish a record
that does not reach this edge.

Caddy obtains and renews publicly trusted certificates automatically after
the hostname resolves to this server and ports 80/TCP and 443/TCP are
reachable. Keep those ports available for certificate issuance and renewal;
UDP 443 may be used for HTTP/3. Verify redirects and TLS from a network outside
the host:

```sh
curl -4 -I http://<project-hostname>/
curl -4 -I https://<project-hostname>/
curl -6 -I https://<project-hostname>/
```

The HTTP response for a configured project should be a 308 redirect to HTTPS,
and HTTPS should serve that hostname's project. Run IPv6 checks only when an
AAAA record and global IPv6 are configured. The local routing test uses a
Caddy internal certificate and verifies routing behavior; it does not request
or verify a public certificate. Public DNS, certificate issuance and renewal,
external firewall behavior, and reachability must be verified on the actual
host.
