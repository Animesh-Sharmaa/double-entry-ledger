.PHONY: up down logs ps migrate migrate-down test lint format format-check typecheck check

ifeq ($(OS),Windows_NT)
VENV_BIN := .venv/Scripts
VENV_PYTHON := $(wildcard $(VENV_BIN)/python.exe)
else
VENV_BIN := .venv/bin
VENV_PYTHON := $(wildcard $(VENV_BIN)/python)
endif

PYTHON := $(if $(VENV_PYTHON),$(VENV_PYTHON),python)

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f

ps:
	docker compose ps

migrate:
	$(PYTHON) -m alembic upgrade head

migrate-down:
	$(PYTHON) -m alembic downgrade -1

test:
	$(PYTHON) -m pytest

lint:
	$(PYTHON) -m ruff check .

format:
	$(PYTHON) -m ruff format .

format-check:
	$(PYTHON) -m ruff format --check .

typecheck:
	$(PYTHON) -m mypy app tests

check: lint format-check typecheck test
