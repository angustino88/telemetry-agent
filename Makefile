.DEFAULT_GOAL := help
.PHONY: help install lint fmt typecheck test cov check build clean

help: ## Show this help
	@grep -E '^[a-z]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

install: ## Create the virtualenv with dev tools
	uv sync

lint: ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

fmt: ## Format and apply safe lint fixes
	uv run ruff format .
	uv run ruff check --fix .

typecheck: ## Type-check src/ (mypy --strict)
	uv run mypy

test: ## Run the tests
	uv run pytest

cov: ## Run the tests with coverage
	uv run pytest --cov --cov-report=term

check: lint typecheck test ## Everything CI runs

build: ## Build wheel and sdist into dist/
	uv build

clean: ## Remove build and cache artifacts
	rm -rf dist build .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov
	find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +
