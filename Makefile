# Everything runs in Docker; the only host requirements are Docker (with Compose) and make.

SHELL := /bin/sh
COMPOSE := docker compose
# One-off commands in the api image. -T: no TTY, so they also work from scripts and CI;
# quiet progress keeps container start-up chatter out of the command's own output.
RUN := $(COMPOSE) --progress quiet run --rm -T api
FIXTURE := ../fixtures/fomc_synthetic_v1.json
# Builds the desk's flows in Langflow. It fails when Langflow still runs an older copy of the tool
# (components are loaded at start), and `make agent` then restarts Langflow and runs it again.
SETUP := $(COMPOSE) --progress quiet --profile agent run --rm -T --no-deps --volume "$(CURDIR)":/work --workdir /work api python demo/langflow/setup.py --url http://langflow:7860 --check

-include .env
WEB_PORT ?= 3000
API_PORT ?= 8000
LANGFLOW_PORT ?= 7862
# The span of stored ticks `make executor` runs over (UTC): the Fed segment loaded by collectors/pmxt/pmxt_to_sql.py.
EXECUTOR_START ?= 2026-05-14T14:00
EXECUTOR_END ?= 2026-05-23T00:00
# The recorded window `make seeker-fed` works on: the folder with the contracts that have order
# books, the day the Fed is read as of (the window's first day), and where the model's answers
# are kept. The contract list is piped into the container, so Docker needs no access to the drive.
FED_FOLDER ?= /Volumes/T7/data/Fed
FED_AS_OF ?= 2026-05-14
FED_WINDOW ?= 2026-05-14 to 2026-05-22
SEEKER_ANSWERS ?= $(CURDIR)/demo/langflow/answers/fed-folder

.DEFAULT_GOAL := help
.PHONY: help demo sample live backfill verifier executor agent seeker-fed seeker-agent seeker-live seeker-clear seeker-today collect-kalshi collect-polymarket up down reset build migrate seed evaluate verify urls test logs ps psql

help: ## List the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

.env:
	cp .env.example .env

demo: .env ## From an EMPTY database: build, migrate, import the synthetic sample, evaluate, start, verify
	@FORCE=$(FORCE) sh demo/scripts/guard-live-data.sh
	$(COMPOSE) --profile live down --volumes --remove-orphans
	$(COMPOSE) build
	$(COMPOSE) up --detach --wait postgres
	$(MAKE) migrate seed evaluate
	$(COMPOSE) up --detach --wait api web
	$(MAKE) verify
	@echo ""
	@$(MAKE) --no-print-directory urls
	@echo "Stop         make down   (keeps the data; make reset also deletes it)"

sample: .env ## Add or re-check the synthetic sample WITHOUT touching the rest of the database
	$(COMPOSE) up --detach --build --wait postgres api web
	$(MAKE) migrate seed evaluate verify

live: .env ## Start live collection: build, migrate, then run api, web and the worker (Fed-decision markets)
	$(COMPOSE) --profile live build
	$(COMPOSE) up --detach --wait postgres
	$(MAKE) migrate
	$(COMPOSE) --profile live up --detach --wait
	@echo ""
	@echo "Live         http://localhost:$(WEB_PORT)/live         <- both venues' order books as they move"
	@echo "Watchlist    http://localhost:$(WEB_PORT)/watchlist    <- approve pairs here; only approved pairs count"
	@echo "API          http://localhost:$(API_PORT)/docs"
	@echo "Worker log   docker compose logs -f worker"
	@echo "Stop         make down   (keeps the data)"

backfill: .env ## Read the history now - venue price history and archived order books (the worker also does this hourly)
	$(RUN) python -m arbscan backfill

verifier: .env ## Run the Verifier now: fee rules of both venues, the topic's contracts, the Seeker's queue (the worker also does this daily)
	$(RUN) python -m arbscan verifier

executor: .env ## Run the simulated executor's standard set over the stored ticks (replaces its earlier results; no order is sent)
	$(RUN) python -m arbscan executor scenarios --start $(EXECUTOR_START) --end $(EXECUTOR_END)

agent: .env ## Start Langflow and build the flow behind the "Ask the Seeker" box on the Watchlist (model key: OPENAI_API_KEY in .env)
	$(COMPOSE) --profile agent up --detach --wait api web langflow
	$(SETUP) || { $(COMPOSE) --profile agent restart langflow && $(COMPOSE) --profile agent up --detach --wait langflow && $(SETUP); }
	$(COMPOSE) --profile agent up --detach --wait api
	@echo ""
	@echo "Ask the Seeker  http://localhost:$(WEB_PORT)/watchlist   <- the box at the top of the page"
	@echo "Langflow        http://localhost:$(LANGFLOW_PORT)        <- the flow \"Seeker Desk\" and its tool"
	@echo "Model key       http://localhost:$(LANGFLOW_PORT)/settings/model-providers   (or demo/scripts/set-api-key.sh OPENAI_API_KEY, then make agent again)"
	@echo "Pairs from      make seeker-agent <- the rules-reading Seeker over the recorded Fed folder; the box finds its pairs in that run"

seeker-fed: .env ## Run the Seeker over the recorded Fed folder: the pairs the "Ask the Seeker" box finds. Its model step goes through Langflow (make agent first)
	@test -f "$(FED_FOLDER)/contracts.jsonl" || { echo "No contracts.jsonl in $(FED_FOLDER). Set FED_FOLDER, or build the folder with backtest/seeker_eval/fed_folder.py."; exit 1; }
	@mkdir -p "$(SEEKER_ANSWERS)"
	$(COMPOSE) --progress quiet --profile agent run --rm -T --no-deps --volume "$(SEEKER_ANSWERS)":/data/seeker api \
		python -m arbscan.agents.seeker --contracts - --folder "$(FED_FOLDER)" --as-of $(FED_AS_OF) --window "$(FED_WINDOW)" --name fed-folder --show 8 < "$(FED_FOLDER)/contracts.jsonl"

seeker-agent: .env ## Run the rules-reading Seeker (Langflow agent + check_sets) over the Fed folder; the box finds its pairs in it. SEEKER_AGENT_ARGS="--series KXFEDDECISION --limit 5" for a sample
	@test -f "$(FED_FOLDER)/contracts.jsonl" || { echo "No contracts.jsonl in $(FED_FOLDER). Set FED_FOLDER, or build the folder with backtest/seeker_eval/fed_folder.py."; exit 1; }
	$(COMPOSE) --progress quiet --profile agent run --rm -T --no-deps api \
		python -m arbscan.agents.rules_seeker --contracts - --folder "$(FED_FOLDER)" --as-of $(FED_AS_OF) --window "$(FED_WINDOW)" --name fed-agent $(SEEKER_AGENT_ARGS) < "$(FED_FOLDER)/contracts.jsonl"

seeker-live: .env ## Run the same Seeker flow over the open Fed markets the scanner collects now (make live); stored as fed-live. With WATCHLIST_CANDIDATES=seeker its pairs fill the Watchlist's candidates as it reads. SEEKER_AGENT_ARGS as above
	$(COMPOSE) --progress quiet --profile agent run --rm -T --no-deps api \
		python -m arbscan.agents.rules_seeker --source live $(SEEKER_AGENT_ARGS)

seeker-clear: .env ## With WATCHLIST_CANDIDATES=seeker: empty the Watchlist's candidates (the run's and the ones the box added) until the next make seeker-live or the next ask in the box, and put every rejected pair back to awaiting review so it can be found again. Keeps every pair, run and decision; approved pairs stay approved. SEEKER_CLEAR_ARGS=--keep-rejected leaves rejections in force
	$(RUN) python -m arbscan.agents.candidates clear $(SEEKER_CLEAR_ARGS)

seeker-today: .env ## Run the Seeker over the contracts both venues list today (the Verifier's listing); stored as fed. With SEEKER_DESK_SOURCE=fed the "Ask the Seeker" box finds its pairs in it. By naming rule only: about three minutes, no model call
	$(COMPOSE) --progress quiet run --rm -T --no-deps --env SEEKER_LLM=off api python -m arbscan.agents.seeker --show 8

collect-kalshi: ## Record Kalshi's Fed order books into SQLite with the collectors/kalshi/ recorder (REST every second; COLLECT_ARGS="--source ws" for the tick-by-tick websocket, needs a Kalshi key); needs uv
	cd collectors/kalshi && uv run --python 3.13 --with-requirements requirements.txt python scripts/run_live.py $(COLLECT_ARGS)

collect-polymarket: ## Record Polymarket's Fed L2 books (WebSocket) into SQL with the collectors/polymarket/ recorder; needs uv
	cd collectors/polymarket && uv run --python 3.13 --with-requirements requirements.txt python main.py $(COLLECT_ARGS)

build: .env ## Build the api and web images
	$(COMPOSE) build

up: .env ## Start postgres, api and web on the existing database (no live collection)
	$(COMPOSE) up --detach --wait

down: ## Stop every container, the worker included, and keep the database volume
	$(COMPOSE) --profile live --profile agent down --remove-orphans

reset: ## Stop everything and DELETE the database volume, collected live data included
	$(COMPOSE) --profile live --profile agent down --volumes --remove-orphans

migrate: .env ## Apply Alembic migrations
	$(RUN) alembic upgrade head

seed: .env ## Import the synthetic FOMC sample (repeatable)
	$(RUN) python -m arbscan seed $(FIXTURE)

evaluate: .env ## Price every pending run
	$(RUN) python -m arbscan evaluate

verify: .env ## Check database == API == each evaluation's page == the sample's expected values, and models == migrations
	$(RUN) alembic check
	$(RUN) python -m arbscan verify --fixture $(FIXTURE)

urls: .env ## Print the page and API addresses of the latest completed run
	@$(RUN) python -m arbscan urls --web-base http://localhost:$(WEB_PORT) --api-base http://localhost:$(API_PORT)

test: .env ## Unit tests (pricing, contracts, sample) - no database needed
	$(COMPOSE) --progress quiet run --rm -T --no-deps api pytest -q

logs: ## Follow the service logs
	$(COMPOSE) --profile live --profile agent logs --follow

ps: ## Show the containers
	$(COMPOSE) --profile live --profile agent ps

psql: ## Open psql in the postgres container
	$(COMPOSE) exec postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$$POSTGRES_DB"'
