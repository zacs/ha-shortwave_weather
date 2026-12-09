# Everything runs in Docker; nothing needs installing on the host.
#
#   make test     build the test image and run every test inside it
#   make soak     one-hour soak run in the container (SOAK_S=600 for a shorter one)
#   make build    build the app image
#   make up       docker compose up -d
#
# Extra `docker build` flags go in BUILD_FLAGS, e.g. BUILD_FLAGS=--no-cache

IMAGE ?= marinewx
BUILD_FLAGS ?=
SOAK_S ?= 3600

.PHONY: build test-image test soak up down logs status clean

build:
	docker build $(BUILD_FLAGS) -t $(IMAGE):latest .

test-image:
	docker build $(BUILD_FLAGS) --target test -t $(IMAGE)-test:latest .

test: test-image
	docker run --rm $(IMAGE)-test:latest

soak: test-image
	mkdir -p soak
	docker run --rm -v "$(CURDIR)/soak:/out" $(IMAGE)-test:latest \
	  python3 -m tests.soak --duration $(SOAK_S) --report /out/soak-report.json

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail 200

status:
	docker compose ps
	@printf 'web UI published on: '; docker compose port marinewx 8080
	@docker compose exec -T marinewx python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=8).read().decode())"

clean:
	rm -rf soak
