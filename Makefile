.PHONY: help build test doctor serve demo

help:
	@echo "Available commands:"
	@echo "  make build   Build the Studio Docker image"
	@echo "  make test    Run the test suite"
	@echo "  make doctor  Check the Docker installation"
	@echo "  make serve   Start Studio with Docker Compose"
	@echo "  make demo    Generate the demo project in Docker"

build:
	docker compose build studio

test:
	docker compose run --rm studio pytest -q

doctor:
	docker compose run --rm studio python -m app.cli doctor

serve:
	docker compose up --build studio

demo:
	docker compose run --rm studio python -m app.cli demo
