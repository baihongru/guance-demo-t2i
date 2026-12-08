.DEFAULT_GOAL := help
CONFIG ?= deploy/config.local.json
COMPONENT ?= all
MODE ?= http
ACTION ?= ensure
RUM_MODE ?= all
OPS_PYTHON = $(if $(wildcard .runtime/cache/ops-venv/bin/python),.runtime/cache/ops-venv/bin/python,python3)
TARGETS := init setup setup-dev render build publish prepare deploy release stop start restart verify credentials inspect forward storage model-download model-import model-check dev-frontend build-frontend-assets browser-install test test-rum test-api test-ui test-worker-integration worker-wheels update-worker-lock sync snapshot clean-cache migrate-runtime migrate-queues
.PHONY: help render-example $(TARGETS) redeploy build-frontend test-browser test-profile-browser test-rum-browser secret profile-secret
help:
	@printf '%s\n' 'First deployment (repository root)' '  make init; edit deploy/config.local.json and deploy/secrets.local.json' '  make setup; make render; make build; make publish; make prepare; make deploy; make verify' 'Updates and lifecycle' '  make deploy | release | start | stop | restart | inspect' '  make build or publish COMPONENT=api|profile|worker|frontend|all' 'Credentials and models' '  make credentials ACTION=ensure|import|push; make storage | model-download | model-import | model-check' 'Verification' '  make verify MODE=http|browser|rum|profile (default http); RUM_MODE=all|live|disabled|init-failure|report-failure' 'Development and local tests' '  make setup-dev; make browser-install; make dev-frontend | build-frontend-assets | forward' '  make test | test-api | test-worker-integration | test-ui | test-rum' 'Maintenance' '  make render-example | sync | snapshot | worker-wheels | update-worker-lock | clean-cache | migrate-runtime | migrate-queues'
render-example:
	@$(OPS_PYTHON) scripts/t2i.py render --config deploy/config.example.json
$(TARGETS):
	@$(OPS_PYTHON) scripts/t2i.py $@ --config "$(CONFIG)" --component "$(COMPONENT)" --mode "$(MODE)" --credentials-action "$(ACTION)" --rum-mode "$(RUM_MODE)"
redeploy: release
build-frontend: build-frontend-assets
test-browser: MODE=browser
test-profile-browser: MODE=profile
test-rum-browser: MODE=rum
test-browser test-profile-browser test-rum-browser: verify
secret profile-secret:
	@printf '%s\n' 'Use make credentials ACTION=ensure, import or push' >&2
	@exit 2
