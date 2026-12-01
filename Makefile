# Everything runs in Docker; the only host requirements are Docker (with Compose) and make.

SHELL := /bin/sh
COMPOSE := docker compose
# One-off commands in the api image. -T: no TTY, so they also work from scripts and CI;
# quiet progress keeps container start-up chatter out of the command's own output.
RUN := $(COMPOSE) --progress quiet run --rm -T api
FIXTURE := ../fixtures/fomc_synthetic_v1.json

-include .env
WEB_PORT ?= 3000
API_PORT ?= 8000

.DEFAULT_GOAL := help
.PHONY: help demo up down reset build migrate seed evaluate verify urls test logs ps psql

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  make %-9s %s\n", $$1, $$2}'

.env:
	cp .env.example .env

demo: .env ## From an EMPTY database: build, migrate, import the sample, evaluate one round, start, verify
	$(COMPOSE) down --volumes --remove-orphans
	$(COMPOSE) build
	$(COMPOSE) up --detach --wait postgres
	$(MAKE) migrate seed evaluate
	$(COMPOSE) up --detach --wait api web
	$(MAKE) verify
	@echo ""
	@$(MAKE) --no-print-directory urls
	@echo "Stop         make down   (keeps the data; make reset also deletes it)"

build: .env ## Build the api and web images
	$(COMPOSE) build

up: .env ## Start postgres, api and web on the existing database
	$(COMPOSE) up --detach --wait

down: ## Stop the containers and keep the database volume
	$(COMPOSE) down --remove-orphans

reset: ## Stop the containers and DELETE the database volume
	$(COMPOSE) down --volumes --remove-orphans

migrate: .env ## Apply Alembic migrations
	$(RUN) alembic upgrade head

seed: .env ## Import the synthetic FOMC sample (repeatable)
	$(RUN) python -m arbscan seed $(FIXTURE)

evaluate: .env ## Price every pending run
	$(RUN) python -m arbscan evaluate

verify: .env ## Check database == API == rendered pages == the sample's expected values, and models == migrations
	$(RUN) alembic check
	$(RUN) python -m arbscan verify --fixture $(FIXTURE)

urls: .env ## Print the page and API addresses of the latest completed run
	@$(RUN) python -m arbscan urls --web-base http://localhost:$(WEB_PORT) --api-base http://localhost:$(API_PORT)

test: .env ## Unit tests (pricing, contracts, sample) - no database needed
	$(COMPOSE) --progress quiet run --rm -T --no-deps api pytest -q

logs: ## Follow the service logs
	$(COMPOSE) logs --follow

ps: ## Show the containers
	$(COMPOSE) ps

psql: ## Open psql in the postgres container
	$(COMPOSE) exec postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$$POSTGRES_DB"'
