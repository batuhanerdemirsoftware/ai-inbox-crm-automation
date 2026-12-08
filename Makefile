.PHONY: up down demo test e2e lint audit secrets eval workflows media clean

up:            ## start n8n (workflows imported and published), the ops API, mock CRM/Slack and Mailpit
	docker compose up -d --build --wait

down:
	docker compose down

demo:          ## send the demo e-mails, seed CRM duplicates, post the demo spreadsheet
	docker compose run --rm demo send-fixtures --demo
	docker compose run --rm demo seed-crm
	docker compose run --rm demo import-file data/contacts-demo.csv

test:          ## unit + integration tests against a real PostgreSQL (separate *_test databases)
	docker compose --profile test run --rm --build tests

e2e:           ## end-to-end: real n8n with the exported workflows, mocks, fault injection
	CRM_FAULT_INJECTION=true docker compose up -d --build --wait
	docker compose --profile test run --rm --build e2e

lint:          ## ruff + mypy --strict + workflow files match scripts/build_workflows.py
	docker compose --profile test run --rm --no-deps tests sh -c \
	  "ruff format --check . && ruff check . && mypy && python scripts/build_workflows.py --check"

workflows:     ## regenerate workflows/*.json from scripts/build_workflows.py
	docker compose --profile test run --rm --no-deps --user "$(shell id -u)" -v "$(PWD)/workflows:/app/workflows" tests python scripts/build_workflows.py

eval:          ## triage eval on the synthetic e-mails (writes eval/report.*)
	docker compose --profile test run --rm --no-deps --user "$(shell id -u)" -v "$(PWD)/eval:/app/eval" tests inboxcrm eval --out eval

audit:         ## known-vulnerability scan of the locked runtime dependencies
	docker compose --profile test run --rm --no-deps tests sh -c \
	  "uv export --no-dev --no-emit-project --format requirements-txt > /tmp/r.txt && pip-audit --strict --require-hashes --disable-pip -r /tmp/r.txt"

secrets:       ## gitleaks over the whole git history
	docker run --rm -v "$(PWD):/repo" zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f git /repo --redact --verbose

media:         ## re-capture docs/portfolio screenshots, the demo GIF and the cover
	./scripts/capture_media.sh

clean:         ## remove containers AND volumes (deletes n8n data, CRM, chat and ops history)
	docker compose --profile test --profile tools --profile media down -v
