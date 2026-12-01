PY ?= .venv/bin/python

.PHONY: venv run test

venv:
	python3 -m venv .venv && $(PY) -m pip install -r requirements.txt

run:                ## API on http://localhost:8000 (interactive docs at /docs)
	$(PY) -m uvicorn roboflow.api:app --reload

test:
	$(PY) -m pytest
