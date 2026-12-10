.PHONY: install test lint format check pre-commit build clean

# Install dependencies
install:
	pip install -e ".[dev,baostock,akshare,mcp]"

# Run tests
test:
	pytest tests/ -v

# Run linting
lint:
	ruff check src/ tests/

# Format code
format:
	ruff format src/ tests/

# Check code style
check:
	ruff check src/ tests/

# Run pre-commit hooks
pre-commit:
	pre-commit run --all-files

# Build package
build:
	python -m build

# Clean up
clean:
	rm -rf build dist *.egg-info .pytest_cache .mypy_cache .ruff_cache .ruff_cache
	find . -type d -name "__pycache__" -exec rm -rf {} +

# Run coverage
coverage:
	coverage run -m pytest tests/
	coverage report -m
	coverage html

# Run all checks (pre-commit + lint + test)
all: pre-commit lint test

# Run pre-commit hooks
pre-commit:
	pre-commit install

# Run mypy type checking
mypy:
	mypy src/ tests/

# Run ruff with auto-fix
ruff-fix:
	ruff check --fix src/ tests/