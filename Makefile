HOSTING_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
export PROJECT
PROJECT_COMPOSE = python3 "$(HOSTING_DIR)/hostctl.py" project compose "$$PROJECT"

.PHONY: help check-project update migrate status logs

help:
	@echo "Production commands (set PROJECT to a registered project ID):"
	@echo "  make update  PROJECT=glorious-magra  Build and start the current source"
	@echo "  make migrate PROJECT=glorious-magra  Run Symfony database migrations"
	@echo "  make status  PROJECT=glorious-magra  Show service status"
	@echo "  make logs    PROJECT=glorious-magra  Follow service logs"

check-project:
	@test -n "$$PROJECT" || { echo "Set PROJECT to a registered project ID." >&2; exit 1; }

update: check-project
	$(PROJECT_COMPOSE) up -d --build

migrate: check-project
	$(PROJECT_COMPOSE) run --rm backend php bin/console doctrine:migrations:migrate --no-interaction

status: check-project
	$(PROJECT_COMPOSE) ps

logs: check-project
	$(PROJECT_COMPOSE) logs -f
