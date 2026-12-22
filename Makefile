# agent-approvals: install the `approvals` command, the agent skill, and the background service.
# MACHINE names this machine for the fleet, once: make install MACHINE=<name>.
SHELL := /bin/bash

SKILL            := approvals
AGENTS_SKILLS_DIR ?= $(HOME)/.agents/skills
CLAUDE_SKILLS_DIR ?= $(HOME)/.claude/skills
APPROVALS_HOME   ?= $(HOME)/.approvals
BIN              := $(HOME)/.local/bin/approvals
LABEL            := com.agent-approvals.listener
# One service per Slack workspace: the main folder, plus each folder inside it with its own config.json.
HOMES            := $(APPROVALS_HOME) $(patsubst %/config.json,%,$(wildcard $(APPROVALS_HOME)/*/config.json))
LEGACY_LABELS    := com.funcountry.approvals
UNIT             := agent-approvals
SYSTEMD_DIR      := $(HOME)/.config/systemd/user
UID              := $(shell id -u)
# Where the service finds the tools it runs. Whoever installs may not have them on PATH (a machine's sync job runs
# with a bare one), so the usual places are looked in too: on one Mac herdr sat in ~/.cargo/bin, the install's PATH
# lacked it, and from November 12 to 15, 2026 no answer could be typed into a session there.
TOOL_DIRS        := $(shell PATH="$$PATH:$(HOME)/.cargo/bin:$(HOME)/.local/bin:/opt/homebrew/bin:/usr/local/bin"; for t in herdr aim uv; do p=$$(command -v $$t 2>/dev/null) && dirname "$$p"; done | awk '!seen[$$0]++' | paste -sd: -)
SERVICE_PATH     := $(HOME)/.local/bin:$(TOOL_DIRS):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin

# The main workspace's service is $(LABEL); another workspace's adds its folder name: $(LABEL).<name>.
# On Linux the systemd units are $(UNIT) and $(UNIT)-<name>.
label_for = if [ "$(1)" = "$(APPROVALS_HOME)" ]; then echo $(LABEL); else echo $(LABEL).$$(basename $(1)); fi
unit_for = if [ "$(1)" = "$(APPROVALS_HOME)" ]; then echo $(UNIT); else echo $(UNIT)-$$(basename $(1)); fi
# The launchd domain a service lives in: where it already runs, else the logged-in session's, else the user domain.
# A Mac nobody is logged in to has no gui domain, and its sync job can't reach one: on Mini 3 on December 16, 2026
# every install failed at bootstrap ("Domain does not support specified action") after the screen session ended.
domain_for = if launchctl print gui/$(UID)/$(1) >/dev/null 2>&1; then echo gui/$(UID); elif launchctl print user/$(UID)/$(1) >/dev/null 2>&1; then echo user/$(UID); elif launchctl print gui/$(UID) >/dev/null 2>&1; then echo gui/$(UID); else echo user/$(UID); fi
# A workspace gets a service on this machine only when this machine can post as its bot: the full service on the
# workspace's hub, delivery to this machine's own sessions elsewhere. `approvals role` says which, or why neither.
# Only a plain "none: why" takes a service away. A role that gives no answer stops the install and leaves the service as
# it was: between 1:14 and 1:23 pm on November 30, 2026, installs removed the running listeners of five machines.
served = { role=$$(APPROVALS_HOME=$(1) $(BIN) role); case "$$role" in hub|delivery) true;; none:*) echo "== $(1): no service here ($$role)"; false;; *) echo "FAIL: approvals role gave no answer for $(1) ($$role); its service is left as it was"; exit 1;; esac; }

.PHONY: install install_cli install_skill install_config machine_file install_service service_tools install_launchd install_systemd verify_install uninstall test test-live

install: install_cli install_skill install_config machine_file install_service
	@for home in $(HOMES); do $(call served,$$home) || continue; echo "== $$home"; APPROVALS_HOME=$$home $(BIN) doctor || exit 1; done
	@echo "Installed. Run 'make verify_install' to check everything."

install_cli:
	uv tool install --force --reinstall .

install_skill:
	@for dir in "$(AGENTS_SKILLS_DIR)" "$(CLAUDE_SKILLS_DIR)"; do \
		mkdir -p "$$dir"; \
		rm -rf "$$dir/$(SKILL)"; \
		cp -R "skills/$(SKILL)" "$$dir/$(SKILL)"; \
		find "$$dir/$(SKILL)" -name __pycache__ -type d -prune -exec rm -rf {} +; \
		echo "skill installed in $$dir/$(SKILL)"; \
	done

install_config:
	@mkdir -p "$(APPROVALS_HOME)/requests" "$(APPROVALS_HOME)/logs"
	@if [ ! -f "$(APPROVALS_HOME)/config.json" ]; then \
		cp config.example.json "$(APPROVALS_HOME)/config.json"; \
		echo "Created $(APPROVALS_HOME)/config.json from config.example.json."; \
		echo "Fill in the channel, approver and token files (see README), then run 'make install' again."; \
		exit 1; \
	fi

machine_file:
	@if [ -n "$(MACHINE)" ]; then \
		mkdir -p "$(APPROVALS_HOME)"; printf '{"name": "%s"}\n' "$(MACHINE)" > "$(APPROVALS_HOME)/machine.json"; \
		echo "this machine is $(MACHINE)"; \
	elif [ ! -f "$(APPROVALS_HOME)/machine.json" ]; then \
		echo "Say which machine this is: make install MACHINE=<name>"; exit 1; \
	fi

# launchd on macOS, systemd elsewhere.
ifeq ($(shell uname),Darwin)
install_service: service_tools install_launchd
else
install_service: service_tools install_systemd
endif

# The service types answers into sessions through herdr; without it every delivery fails where only a log shows it.
service_tools:
	@PATH="$(SERVICE_PATH)" command -v herdr >/dev/null || { echo "FAIL: herdr is not on the service's PATH ($(SERVICE_PATH)), so answers could not be typed into sessions here"; exit 1; }

install_launchd:
	@for l in $(LEGACY_LABELS); do launchctl bootout $$($(call domain_for,$$l))/$$l 2>/dev/null || true; rm -f "$(HOME)/Library/LaunchAgents/$$l.plist"; done
	@mkdir -p "$(HOME)/Library/LaunchAgents"
	@# A running service whose definition is unchanged is only restarted. Registering one afresh (bootstrap) is
	@# refused from some agent sessions, which left a workspace's service down after an install.
	@for home in $(HOMES); do \
		label=$$($(call label_for,$$home)); plist="$(HOME)/Library/LaunchAgents/$$label.plist"; dom=$$($(call domain_for,$$label)); \
		if ! $(call served,$$home); then launchctl bootout gui/$(UID)/$$label 2>/dev/null || true; launchctl bootout user/$(UID)/$$label 2>/dev/null || true; rm -f "$$plist"; continue; fi; \
		mkdir -p "$$home/logs"; \
		new=$$(sed -e "s|@LABEL@|$$label|g" -e 's|@BIN@|$(BIN)|g' -e 's|@HOME@|$(HOME)|g' \
		    -e "s|@APPROVALS_HOME@|$$home|g" -e 's|@PATH@|$(SERVICE_PATH)|g' launchd/listener.plist.in); \
		if [ "$$(cat "$(HOME)/.config/launch-agents/session-type" 2>/dev/null)" = Background ]; then \
			sh launchd/background.sh "$$label" "$$plist" "$$new" || exit 1; continue; \
		fi; \
		if launchctl print $$dom/$$label >/dev/null 2>&1 && [ "$$new" = "$$(cat "$$plist" 2>/dev/null)" ]; then \
			launchctl kickstart -k $$dom/$$label || { echo "FAIL: service $$label did not restart"; exit 1; }; \
			echo "service $$label restarted"; continue; \
		fi; \
		launchctl bootout $$dom/$$label 2>/dev/null || true; \
		for i in $$(seq 50); do launchctl print $$dom/$$label >/dev/null 2>&1 || break; sleep 0.2; done; \
		printf '%s\n' "$$new" > "$$plist"; \
		launchctl bootstrap $$dom "$$plist" || { echo "FAIL: service $$label did not start; run 'launchctl bootstrap $$dom $$plist' in a plain terminal"; exit 1; }; \
		echo "service $$label started"; \
	done

install_systemd:
	@mkdir -p "$(SYSTEMD_DIR)"
	@for home in $(HOMES); do \
		unit=$$($(call unit_for,$$home)); file="$(SYSTEMD_DIR)/$$unit.service"; \
		if ! $(call served,$$home); then systemctl --user disable --now $$unit 2>/dev/null || true; rm -f "$$file"; continue; fi; \
		mkdir -p "$$home/logs"; \
		sed -e 's|@BIN@|$(BIN)|g' -e 's|@HOME@|$(HOME)|g' -e "s|@APPROVALS_HOME@|$$home|g" -e 's|@PATH@|$(SERVICE_PATH)|g' \
		    systemd/listener.service.in > "$$file"; \
		systemctl --user daemon-reload && systemctl --user enable $$unit && systemctl --user restart $$unit \
		    || { echo "FAIL: service $$unit did not start"; exit 1; }; \
		echo "service $$unit started"; \
	done

verify_install:
	@for dir in "$(AGENTS_SKILLS_DIR)" "$(CLAUDE_SKILLS_DIR)"; do \
		diff -rq "skills/$(SKILL)" "$$dir/$(SKILL)" >/dev/null || { echo "FAIL: $$dir/$(SKILL) is missing or differs from the repo"; exit 1; }; \
	done
	@command -v approvals >/dev/null || { echo "FAIL: approvals is not on PATH"; exit 1; }
	@for home in $(HOMES); do \
		$(call served,$$home) || continue; \
		label=$$($(call label_for,$$home)); unit=$$($(call unit_for,$$home)); \
		if [ "$$(uname)" = "Darwin" ]; then \
			domain=$$($(call domain_for,$$label)); \
			[ "$$(cat "$(HOME)/.config/launch-agents/session-type" 2>/dev/null)" = Background ] && domain=user/$(UID); \
			launchctl print $$domain/$$label 2>/dev/null | grep -q 'state = running' || { echo "FAIL: service $$label is not running in $$domain"; exit 1; }; \
		else \
			systemctl --user is-active --quiet $$unit || { echo "FAIL: service $$unit is not running"; exit 1; }; \
		fi; \
		echo "== $$home"; APPROVALS_HOME=$$home $(BIN) doctor || exit 1; \
	done
	@echo "OK: skill, command, services and Slack access all check out"

uninstall:
	@for home in $(HOMES); do \
		label=$$($(call label_for,$$home)); unit=$$($(call unit_for,$$home)); \
		if [ "$$(uname)" = "Darwin" ]; then \
			launchctl bootout gui/$(UID)/$$label 2>/dev/null || true; launchctl bootout user/$(UID)/$$label 2>/dev/null || true; \
			rm -f "$(HOME)/Library/LaunchAgents/$$label.plist"; \
		else \
			systemctl --user disable --now $$unit 2>/dev/null || true; rm -f "$(SYSTEMD_DIR)/$$unit.service"; \
		fi; \
	done
	@rm -rf "$(AGENTS_SKILLS_DIR)/$(SKILL)" "$(CLAUDE_SKILLS_DIR)/$(SKILL)"
	-@uv tool uninstall approvals
	@echo "Removed the service, skill and command. Records and config remain in $(APPROVALS_HOME)."

test:
	uv run pytest -q

test-live:
	@echo "The live end-to-end scenarios use real agent sessions and Slack. See docs/testing.md."
