setup:
	python -m venv .venv
	. .venv/bin/activate && pip install -r requirements.txt

run:
	. .venv/bin/activate && uvicorn app.main:app --reload

test:
	. .venv/bin/activate && pytest

up:
	docker compose up --build -d

demo-seed:
	docker compose exec -T db psql -U dq -d dqdemo -f /app/scripts/demo_seed.sql

demo-break:
	docker compose exec -T db psql -U dq -d dqdemo -f /app/scripts/demo_break.sql

run-now:
	$(MAKE) wait-health
	curl -X POST http://localhost:8000/datasets/1/run-now

down:
	docker compose down

logs:
	docker compose logs -f --tail=200

demo: down up demo-seed
	$(MAKE) wait-health
	@for i in 1 2 3 4 5; do curl -sf -X POST http://localhost:8000/datasets/1/run-now && break || sleep 2; done
	@echo "Open http://localhost:8000/health"
	@echo "Open http://localhost:8000/datasets"

demo-break-flow: demo-break
	$(MAKE) wait-health
	@curl -X POST http://localhost:8000/datasets/1/run-now

wait-health:
	@echo "Waiting for http://localhost:8000/health ..."
	@for i in $$(seq 1 60); do curl -sf http://localhost:8000/health >/dev/null && echo "Health OK" && exit 0 || sleep 1; done; exit 1

demo-video:
	@echo "Demo recording script:"
	@echo "1) make demo"
	@echo "2) open http://localhost:8000/datasets"
	@echo "3) Click into the dataset and show the run detail."
	@echo "4) make demo-break-flow"
	@echo "5) Refresh dataset page and show FAIL + alert."
