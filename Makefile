.PHONY: install lint format typecheck test coverage check eval calibrate demo hooks migrate up down docker-build docker-run

install:
	uv sync

lint:
	uv run ruff check .

format:
	uv run ruff format .

typecheck:
	uv run mypy

test:
	uv run pytest

coverage:
	uv run pytest --cov --cov-report=term --cov-report=xml

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy src tests evals
	uv run pytest

# Costs money: runs the dataset against the real model. Options: make eval ARGS="--repeats 3"
eval:
	uv run python -m evals $(ARGS)

# Costs money: compares the LLM judge with the labels in evals/calibration. ARGS=label: free,
# asks for the labels
calibrate:
	uv run python -m evals.calibrate $(ARGS)

# Costs a little money: records docs/demo/demo.gif with the real model. Needs Docker
demo:
	uv run python -m docs.demo.record

hooks:
	uv run pre-commit install

migrate:
	uv run python -m pool_prices.migrate

up:
	docker compose up --build -d

down:
	docker compose down

docker-build:
	docker build -t pool-prices .

docker-run:
	docker run --rm --env-file .env \
	  -e DATABASE_URL="$$(grep ^DATABASE_URL= .env | cut -d= -f2- | sed 's/@localhost:/@host.docker.internal:/')" \
	  -p 8000:8000 pool-prices
