.PHONY: up down cost history init plan destroy web

up:
	terraform apply -auto-approve
	@echo "--- Spot tracker (may need manual run if instance still provisioning) ---"
	@python3 spot-tracker.py start || true

down:
	@python3 spot-tracker.py stop
	@terraform destroy -auto-approve

cost:
	@python3 spot-tracker.py cost

history:
	@python3 spot-tracker.py history

web:
	@python3 server.py

init:
	@terraform init

plan:
	@terraform plan

destroy:
	@python3 spot-tracker.py stop
	@terraform destroy -auto-approve
