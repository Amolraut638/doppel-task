.PHONY: help up down build logs migrate makemigration seed demo test lint shell

PYTHON ?= python
DOCKER_COMPOSE ?= docker compose

help:
	@echo "PayReminder Makefile targets:"
	@echo "  up             Start all services with Docker Compose"
	@echo "  down           Stop all services and remove containers"
	@echo "  build          Rebuild Docker images"
	@echo "  logs           Tail logs from all services"
	@echo "  migrate        Run Alembic migrations (upgrade head)"
	@echo "  makemigration  Create a new Alembic revision (usage: make makemigration msg='...')"
	@echo "  seed           Run idempotent database seed script"
	@echo "  demo           Run end-to-end local pipeline demo (SQLite + fakeredis)"
	@echo "  test           Run pytest suite"
	@echo "  lint           Run ruff linter"
	@echo "  shell          Open bash shell in api container"

up:
	$(DOCKER_COMPOSE) up --build -d

down:
	$(DOCKER_COMPOSE) down

build:
	$(DOCKER_COMPOSE) build

logs:
	$(DOCKER_COMPOSE) logs -f

migrate:
	$(DOCKER_COMPOSE) run --rm migrate

makemigration:
	$(DOCKER_COMPOSE) run --rm api alembic revision --autogenerate -m "$(msg)"

seed:
	$(DOCKER_COMPOSE) exec api python -m scripts.seed

demo:
	$(PYTHON) -m scripts.demo

test:
	$(PYTHON) -m pytest -v

lint:
	$(PYTHON) -m ruff check app tests scripts

shell:
	$(DOCKER_COMPOSE) exec api /bin/sh
