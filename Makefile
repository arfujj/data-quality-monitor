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
	curl -X POST http://localhost:8000/datasets/1/run-now

down:
	docker compose down

logs:
	docker compose logs -f --tail=200

demo: down up demo-seed
	@for i in 1 2 3 4 5; do curl -sf -X POST http://localhost:8000/datasets/1/run-now && break || sleep 2; done
	@echo "Open http://localhost:8000/health"
	@echo "Open http://localhost:8000/datasets"

demo-break-flow: demo-break
	@curl -X POST http://localhost:8000/datasets/1/run-now
