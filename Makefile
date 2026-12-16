# SchoolSync: fill in every target. On a machine with only Python 3.11+ and PostgreSQL 16,
#   make setup migrate seed run   starts the service, and   make test   runs all your tests.
# Settings come from the environment (see .env.example). Keep these targets; add more if you like.

VENV := .venv
PYTHON := $(shell if [ -x "$(VENV)/bin/python" ]; then echo "$(VENV)/bin/python"; else echo "$(VENV)/Scripts/python.exe"; fi)
PIP := $(PYTHON) -m pip

.PHONY: setup migrate seed run test

setup:    ## create a virtual environment and install dependencies
	python3 -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements.txt
	$(PIP) install -e .

migrate:  ## create every table your service needs, on an empty database
	$(PYTHON) -m alembic upgrade head

seed:     ## load the raw rows (hint: python seed/load_seed.py)
	$(PYTHON) seed/load_seed.py

run:      ## start the API on http://localhost:8000
	$(PYTHON) -m uvicorn schoolsync.main:app --host 0.0.0.0 --port 8000

test:     ## run your unit and database tests, then tests/public against the running service
	$(PYTHON) -m pytest tests/unit tests/integration -v
	$(PYTHON) -m pytest tests/public -v
