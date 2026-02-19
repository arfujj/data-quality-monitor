setup:
	python -m venv .venv
	. .venv/bin/activate && pip install -r requirements.txt

run:
	. .venv/bin/activate && uvicorn app.main:app --reload

test:
	. .venv/bin/activate && pytest

up:
	docker compose up --build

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
