PY := .venv/Scripts/python.exe

.PHONY: install run migrate migrations superuser test lint fmt shell schema

install:
	$(PY) -m pip install -r requirements-dev.txt

run:
	$(PY) manage.py runserver

migrations:
	$(PY) manage.py makemigrations

migrate:
	$(PY) manage.py migrate

superuser:
	$(PY) manage.py createsuperuser

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .

fmt:
	$(PY) -m ruff check --fix . && $(PY) -m black .

shell:
	$(PY) manage.py shell

schema:
	$(PY) manage.py spectacular --file schema.yml
