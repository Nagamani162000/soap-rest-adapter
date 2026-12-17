.PHONY: install install-dev lint format test test-cov security mock dev docker-up docker-down clean

# ── Python env ────────────────────────────────────────────────────────────────
install:
	pip install -r requirements.txt

install-dev:
	pip install -r requirements.txt -r requirements-dev.txt

# ── Code quality ──────────────────────────────────────────────────────────────
lint:
	ruff check .

format:
	ruff format .

# ── Tests ─────────────────────────────────────────────────────────────────────
test:
	pytest tests/ -q

test-cov:
	pytest tests/ -q --cov=app --cov-report=term-missing --cov-report=html

# ── Security ──────────────────────────────────────────────────────────────────
security:
	pip-audit -r requirements.txt

# ── Local dev servers ─────────────────────────────────────────────────────────
mock:
	uvicorn mock.legacy:create_mock --factory --port 8001 --reload

dev:
	uvicorn app.main:app --port 8000 --reload

# ── Docker ────────────────────────────────────────────────────────────────────
docker-up:
	docker compose up --build -d

docker-down:
	docker compose down

# ── Housekeeping ──────────────────────────────────────────────────────────────
clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null; \
	find . -name "*.pyc" -delete 2>/dev/null; \
	rm -rf .coverage htmlcov .pytest_cache
