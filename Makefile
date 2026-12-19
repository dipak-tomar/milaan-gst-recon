.PHONY: test sabotage eval lint up down demo k8s-validate k8s-e2e k8s-apply

test:  ## real Postgres in Docker, migrations run by a role that is not a superuser
	docker compose up -d --wait db
	uv run pytest

sabotage:  ## break isolation on purpose and check that the tests notice
	./scripts/sabotage.sh

eval:  ## matching quality and speed on synthetic data, saved to eval/RESULTS.md
	uv run python eval/run_eval.py --write

lint:
	uv run ruff check .
	uv run ruff format --check .

up:
	docker compose up -d --build

down:
	docker compose down

demo:  ## start everything, add two invented firms, walk through the product
	./scripts/demo.sh

k8s-validate:  ## schema check, no cluster needed
	for o in local production; do kubectl kustomize deploy/k8s/overlays/$$o | kubeconform -strict -summary -kubernetes-version 1.36.0 -; done
	kubeconform -strict -summary deploy/k8s/create-firm.yaml

k8s-e2e:  ## create a kind cluster, deploy, test, delete it
	./scripts/k8s_e2e.sh

k8s-apply:  ## OVERLAY=local|production, to the current kubectl context
	kubectl delete job milaan-migrate -n milaan --ignore-not-found
	kubectl apply -k deploy/k8s/overlays/$(OVERLAY)
