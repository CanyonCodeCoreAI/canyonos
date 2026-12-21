# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Global Controller: deploys a workflow group's agents, runs the reconciler and OTel
Collector beside it, and tracks controller health in Redis."""
# Global Controller
# Daemon process that maintains a routing table in Redis for multiple local controllers.
# Periodically polls Redis to check controller health and updates the routing table.

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import asdict
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property

import grpc
import redis
import yaml
from redis.exceptions import AuthenticationError
from canyonos_core.controller.controller_context import (
    ControllerContext,
    _is_local_host,
    _redis_connect_host,
    default_redis_port,
    list_replicas,
)
from canyonos_core.auth import API_KEY_HASH_KEY, api_key_hash_from_env
from canyonos_core.controller import governance, request_deadlines, scaling
from canyonos_core.controller.lost_root_calls import LostRootCalls
from canyonos_core.controller.orchestrator import Orchestrator, orchestrator_for
from canyonos_core.endpoint import (
    ADDRESS_KEY,
    APPLIED_DEPLOY_KEY,
    FINISHING_KEY,
    WEBHOOKS_KEY,
    endpoint_record,
)
from canyonos_shared.endpoint import IDENTITY_KEY
from canyonos_shared.failure_codes import REQUEST_FINISHED, REQUEST_TIMED_OUT
from canyonos_core.scaling import contract
from canyonos_core.controller.utils import (
    otel_collector,
    otel_writer,
    pricing_refresh,
)
from canyonos_core.controller.utils.otel_writer import (
    send_telemetry,
    store_replica_output,
)
from canyonos_core.controller.utils.container_log import dump_container_log
from canyonos_core.controller.utils.container_names import (
    DOCKER_PROJECT_ENV,
    docker_group,
    docker_group_label_args,
    metrics_container_name,
    redis_container_name,
)
from canyonos_core.llm_gateway import llms, pricing
from canyonos_core.llm_gateway.budget import MAX_COST_PER_REQUEST_KEY, ON_MAX_COST_KEY
from canyonos_core.llm_gateway.routing import ROUTER_URLS_KEY
from canyonos_core.reconciler import state
from canyonos_core.reconciler.replicas import (
    machine_metrics_key,
    private_ip_for_other_machines,
    start_local_metrics_collector,
)
from canyonos_core.controller.utils.config_specs import write_config_specs
from canyonos_core.workspace_upload import (
    code_fingerprints,
    fingerprints,
    workspace_digests,
)
from canyonos_core.controller.utils.config_env import (
    expand_env_value,
    read_dotenv,
)
from canyonos_core.controller.utils import internal_ca
from canyonos_core.controller.utils.process_supervisor import ProcessSupervisor
from canyonos_shared.port_utils import is_port_conflict
from canyonos_core.controller.utils.redis_utils import _wait_for_redis
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    resource_limit_args,
)
from canyonos_core.controller.utils import redis_users
from canyonos_core.controller.utils.redis_container import (
    REDIS_IMAGE,
    redis_run_args,
    redis_server_command,
    remove_redis_volume,
)
from canyonos_core.controller.utils import request_end
from canyonos_core.controller.utils.redis_client import (
    REQUEST_ENDED_FIELD,
    RedisClient,
    connection_options,
    holds_functions,
    load_functions,
    write_unless_locked,
)
from canyonos_core.controller.utils import postgres_writer, redis_upgrade
from canyonos_core.controller.utils.redis_memory import RedisMemoryGuard
from canyonos_core.controller.utils.grpc_options import open_channel
from canyonos_core.controller.utils.request_cleanup import cleanup_requests
from canyonos_core.schema import (
    SchemaError,
    check_deployment,
    load_deployment,
    qualified_name,
    workflow_names,
)
from canyonos_core.schema.manifest import ROUTER_PICKS
from canyonos_core.schema.otel_destinations import is_local_api_endpoint
from canyonos_core.schema.yaml_lines import parse_failure

import local_controller_pb2
import local_controller_pb2_grpc

logging.basicConfig(level=logging.INFO)
# How long a finished request may wait for its telemetry to be delivered before cleanup
# goes on without it (see _clean_undelivered).
TELEMETRY_WAIT_SECONDS = 600
# How long the Global Controller waits for a replica to take the failure of a question
# it asked, when the question's request ended.
END_REQUEST_TIMEOUT_SECONDS = 10
# How many of those failures are sent at once, off the cleanup loop.
QUESTION_NOTE_WORKERS = 8
# Tries of a root call sent again to a replica that answers ABORTED (_send_call).
SEND_CALL_TRIES = 3
# How long a replica judged lost (lost_root_calls) gets no failure of a question.
LOST_ADDRESS_SECONDS = 600

logger = logging.getLogger(__name__)

# Teardown waits this long for the reconciler to drain every replica and terminate every
# machine: the 180-second drain plus removal; any left over keep Redis up for the next startup.
STOP_TIMEOUT_SECONDS = 240

GLOBAL_CONTROLLER_LOG_SOURCE = "Global Controller"

# How a Redis this Global Controller would adopt answers its probe (`_probe_redis`).
REDIS_ANSWERS = "answers"
REDIS_REFUSES_PASSWORD = "refuses the password"
REDIS_SILENT = "silent"

# How long a replica may stay short of "healthy" before the deploy is called dead; covers the slowest cold start.
CONTROLLER_READY_TIMEOUT_SECONDS = 360

# Statuses a container publishes on its way out. Nothing republishes over them, so
# waiting on one can only ever time out.
_TERMINAL_STATUSES = frozenset({"failed", "stopped"})


def _live_first(version):
    """Decides which version of a prompt agents get: the one marked `live: true`, otherwise the one with the highest `-v<n>`, and if those tie, the most recently updated."""
    n = re.search(r"-v(\d+)$", str(version.get("version", "")))
    return (
        version.get("live") is True,
        int(n.group(1)) if n else 0,
        version.get("updated_at") or "",
    )


def _live_prompts(document, path):
    """Checks that prompts.yaml is well formed and returns the version agents should get for each prompt, raising an error that names the problem if the file is malformed."""
    prompts = (document.get("prompts") or {}) if isinstance(document, dict) else None
    if not isinstance(prompts, dict):
        raise RuntimeError(f"{path} must have a `prompts:` mapping of prompt names.")
    live = {}
    for name, versions in prompts.items():
        if not isinstance(versions, list) or not all(
            isinstance(version, dict) for version in versions
        ):
            raise RuntimeError(
                f"{path}: prompt {name!r} must be a list of versions, each with `version` and `content`."
            )
        if versions:
            live[name] = max(versions, key=_live_first)
    return live


def _read_config_file(config_dir, name):
    """`(document, path)` for the workflow config file `<name>.yaml` in `config_dir`,
    or `(None, path)` when the workflow has none. Raises RuntimeError naming the file
    when it is not UTF-8, not valid YAML, or not a mapping."""
    path = os.path.relpath(os.path.join(config_dir, f"{name}.yaml"))
    if not os.path.isfile(path):
        return None, path
    try:
        with open(path, encoding="utf-8") as f:
            document = yaml.safe_load(f) or {}
    except yaml.YAMLError as exc:
        line, detail = parse_failure(exc)
        raise RuntimeError(f"{path}:{line}: is not valid YAML: {detail}") from exc
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"{path} is not UTF-8 text; save it as UTF-8.") from exc
    if not isinstance(document, dict):
        raise RuntimeError(f"{path} must be a mapping of keys to values.")
    return document, path


def _policy_rules(document, path, qualify):
    """A workflow's policy.yaml rules, most specific first so the first that matches a
    request decides, with each `access` list naming agents as `qualify` does."""
    rules = document.get("rules", []) if isinstance(document, dict) else None
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        raise RuntimeError(
            f"{path} must be a mapping with a `rules:` list of mappings."
        )
    for rule in rules:
        if isinstance(rule.get("access"), list):
            rule["access"] = [qualify(agent) for agent in rule["access"]]
    rules.sort(key=lambda rule: len(rule.get("match", {})), reverse=True)
    return rules


def _merge_llm_entry(entries, name, entry, qualify, path, workflow_agents):
    """Add a workflow's llms.yaml `entry` to `entries`, its agents named as `qualify`
    does. Without `agents:`, every one of `workflow_agents` may call the model,
    uncapped. Two workflows may share an entry only when they set it the same way,
    since the gateway prices and caps every call by the one entry."""
    if not isinstance(entry, dict):
        raise RuntimeError(f"{path}: entry {name} must be a mapping.")
    agents = entry.get("agents")
    if agents is None:
        agents = dict.fromkeys(workflow_agents)
    if not isinstance(agents, dict):
        raise RuntimeError(
            f"{path}: entry {name}: agents must map each agent name to its cap, "
            "like `IntentAgent: 0.01`"
        )
    settings = {key: value for key, value in entry.items() if key != "agents"}
    merged = entries.setdefault(name, {**settings, "agents": {}})
    if {key: value for key, value in merged.items() if key != "agents"} != settings:
        raise RuntimeError(
            f"{path}: entry {name} is set differently by another workflow; give one "
            "of them another name."
        )
    merged["agents"].update({qualify(agent): cap for agent, cap in agents.items()})


class GlobalController(ControllerContext):
    """
    Daemon that manages a routing table across the local controllers of multiple replicas.

    At startup it reads a YAML config file listing known agents, writes the
    initial routing table to Redis, then enters a polling loop that periodically
    checks controller health and refreshes the table.

    Designed to be subclassed — override the _on_* hooks to extend behavior.
    """

    POLICY_RULES_KEY = "policy:rules"
    # Redis keys of the config files last published, so a removed file's key is cleared.
    CONFIG_FILES_KEY = "config:files"

    def __init__(self, workspace):
        super().__init__(workspace)

        self.cleanup_interval = self.config.get("cleanup_interval", 10)
        self.running = False
        self._stopping = False
        self._metrics_collectors = {}  # host -> collector container name (one per host)
        self._last_status = {}  # address -> last known status
        self._lc_stubs = {}  # address -> gRPC stub
        self._lc_stubs_lock = threading.Lock()
        # Sends the failures of questions whose request ended (_fail_question), so a
        # replica that does not answer never holds up the cleanup loop.
        self._question_notes = ThreadPoolExecutor(
            max_workers=QUESTION_NOTE_WORKERS, thread_name_prefix="question-note"
        )
        # Replicas judged lost, by address, with when: no note is sent to them.
        self._lost_addresses = {}
        # Clean up anything a previous run left behind
        self.orchestrator.remove_stale_containers()

        self.process_supervisor = ProcessSupervisor()
        try:
            # Start what the replicas need, then write routing table and policies
            self.orchestrator.start_support_services()
            # Before any replica starts: agents may run only these functions, never a script.
            load_functions(self.redis.client)
            # Fetched before any replica starts, so every gateway finds them in Redis at startup.
            self.llm_prices = {
                **pricing_refresh.litellm_prices(),
                **pricing_refresh.openrouter_prices(),
            }
            pricing.add_prices(self.llm_prices)
            self._apply_config(
                self._read_config_folder(), load_deployment(self.workspace)
            )
            # A stop killed midway leaves the flag set; clear it or the fleet stays at zero.
            state.clear_stopping(self.redis)
            # A flag left by the last deploy would launch its images before these are built.
            state.clear_images_ready(self.redis)
            logger.info(
                "Global controller initialized with %d controller(s).",
                len(self.agent_specs),
            )

            self._process_logs = None
            if self.config.get("logs", True):
                self._process_logs = otel_writer.ProcessLogHandler(
                    GLOBAL_CONTROLLER_LOG_SOURCE, self.config.get("workflow_group_id")
                )
                logging.getLogger().addHandler(self._process_logs)
            self.orchestrator.register_background_processes(self.process_supervisor)
            # A reconciler heartbeat older than this is from an earlier run.
            self._reconciler_since = time.time()
            self.process_supervisor.start_all()
            self._collector_destinations = self._otel_destinations(
                self.config.get("otel", {}), self.config.get("workflow_group_id")
            )
            otel_collector.run(self.process_supervisor, self._collector_destinations)

            self._cleanup_ready = threading.Event()
            self._cleanup_thread = threading.Thread(
                target=self._cleanup_loop, daemon=True
            )
            self._cleanup_thread.start()

            # On its own thread, so making room in Redis never holds up a poll.
            self._memory_guards = {}
            self._memory_thread = threading.Thread(
                target=self._memory_loop, daemon=True
            )
            self._memory_thread.start()
        except Exception:
            try:
                self.process_supervisor.terminate_all()
            except Exception as cleanup_error:
                logger.warning(
                    "Failed to stop supervised processes after initialization failure: %s",
                    cleanup_error,
                )
            self.orchestrator.undo_support_services()
            raise

    @cached_property
    def orchestrator(self) -> Orchestrator:
        """Who runs this workflow group's replicas (controller/orchestrator.py), picked on first use."""
        return orchestrator_for(self)

    # ------------------------------------------------------------------ #
    #  Stale container removal                                             #
    # ------------------------------------------------------------------ #

    def _remove_stale_containers(self):
        """Remove this machine's Redis and metrics containers left stopped by previous runs."""
        logger.info("Checking for stale containers from previous runs...")
        for container_name in (
            redis_container_name("localhost"),
            metrics_container_name("localhost"),
        ):
            try:
                inspect = self._run_cmd(
                    ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
                    "localhost",
                )
                if inspect.returncode == 0 and inspect.stdout.strip() == "true":
                    continue  # already running -- reused, not stale
                self._run_cmd(["docker", "rm", "-f", "-v", container_name], "localhost")
            except Exception:
                pass  # Container didn't exist, that's fine

        logger.info("Stale container removal complete.")

    # ------------------------------------------------------------------ #
    #  Config                                                             #
    # ------------------------------------------------------------------ #

    def _otel_destinations(self, otel_cfg, workflow_group_id):
        """The destinations the collector forwards to: otel.destinations with ${ENV_VAR}
        refs expanded, plus the CanyonOS API CANYONOS_API_OTLP_ENDPOINT names, which
        takes workflow group `workflow_group_id`'s telemetry under that group's own path.

        The local CanyonOS API is left out, since telemetry is written straight to its
        database, and so is any destination the orchestrator says this process cannot
        reach, such as host.docker.internal on Kubernetes."""
        destinations = []
        for destination in expand_env_value(otel_cfg.get("destinations") or []):
            endpoint = str(destination.get("endpoint", ""))
            if is_local_api_endpoint(endpoint):
                continue
            if not self.orchestrator.can_reach(endpoint):
                logger.info(
                    "Skipping OTel destination %s: %s cannot be reached from where "
                    "the Global Controller runs.",
                    destination.get("name"),
                    endpoint,
                )
                continue
            destinations.append(destination)
        # CANYONOS_DASHBOARD_OTLP_ENDPOINT is its name before 0.2.5, which an older
        # operator sets; read too until v0.2.6.
        api_endpoint = os.environ.get("CANYONOS_API_OTLP_ENDPOINT") or os.environ.get(
            "CANYONOS_DASHBOARD_OTLP_ENDPOINT"
        )
        if api_endpoint:
            destinations.append(
                {
                    "name": "canyonos-api",
                    "protocol": "http",
                    "endpoint": api_endpoint.rstrip("/")
                    + f"/v1/workflow-groups/{workflow_group_id}",
                    "signal_prefix": "",
                }
            )
        return destinations

    def parse_config(self):
        """Parse the workflow group's config without applying it: returns (manifest,
        config files, config). Raises SchemaError or RuntimeError when it is invalid."""
        manifest, violations = check_deployment(self.workspace)
        if violations:
            raise SchemaError(violations)
        return manifest, self._read_config_folder(), self._load_config(self.workspace)

    def reload_config(self):
        """Re-read the config, republish the spec, and let the reconciler converge.
        Raises SchemaError, changing nothing, when the edited config is invalid."""
        logger.info("Reloading the workflow group in %s", self.workspace)
        # Parse every file before writing anything, so a broken one leaves Redis untouched.
        manifest, config_files, self.config = self.parse_config()
        previous = set(self.agent_specs_by_name)
        self._set_agent_specs(self.config.get("agents", []))
        self.poll_interval = self.config.get("poll_interval", 5)
        self._apply_config(config_files, manifest)
        removed = previous - set(self.agent_specs_by_name)
        self.orchestrator.forget_removed_agents(removed)
        if removed:
            self.redis.srem(state.STOPPED_AGENTS_KEY, *removed)

        # The poll loop restarts the collector: only it touches the process supervisor.
        self._collector_destinations = self._otel_destinations(
            self.config.get("otel", {}), self.config.get("workflow_group_id")
        )

    def _apply_config(self, config_files, manifest):
        """Publish the loaded config to Redis: agent specs, replica counts, policies,
        identity, and the routes and webhooks the CanyonOS API serves, read from the
        validated `manifest`."""
        # In the spec, so the reconciler never sees a new code version with an old config.
        digests = workspace_digests(self.workspace)
        code = code_fingerprints(self.workspace, digests)
        for agent_spec in self.agent_specs:
            agent_spec["code_version"] = code.get(agent_spec.get("workflow"), "")
        write_config_specs(self.agent_specs, self.redis)
        # Overwrites any edits made through the CanyonOS API, except prompts: the API owns prompts:config.
        self._write_policies(*config_files)
        # After the policies, which decide the agents that keep their live count.
        self._apply_configured_replicas()
        self._write_identity()
        self._write_api_key_hash()
        self.redis.set(
            WEBHOOKS_KEY,
            json.dumps([asdict(webhook) for webhook in manifest.endpoint.webhooks]),
        )
        self.redis.replace_hash(ADDRESS_KEY, endpoint_record(manifest))
        # A deploy takes new calls again: a flag left by an older deploy would refuse them
        # all. A restart applies the deploy it last applied and keeps the flag.
        applied_deploy = hashlib.sha256(
            json.dumps(
                [fingerprints(digests), api_key_hash_from_env(os.environ)]
            ).encode()
        ).hexdigest()
        if self.redis.get(APPLIED_DEPLOY_KEY) != applied_deploy:
            self.redis.delete(FINISHING_KEY)
            self.redis.set(APPLIED_DEPLOY_KEY, applied_deploy)

    def _read_config_folder(self):
        """Parse every workflow's config files into what the workflow group publishes:
        returns (policy rules by workflow, payloads by Redis key, prompts.yaml's live
        versions or None, governance.yaml's rules or None, llms.yaml's
        max_cost_per_request and on_max_cost by Redis hash and workflow). Agent names
        in the files become `<workflow>.<agent>`, as in the agent specs. A file that is not UTF-8, not
        valid YAML, or not the expected shape raises a RuntimeError that names it."""
        rules = {}
        scaling_policies = {}
        llm_entries = {}
        prompts = None
        governance_seed = None
        budgets = {MAX_COST_PER_REQUEST_KEY: {}, ON_MAX_COST_KEY: {}}
        limits = {key: {} for key, _ in governance.LIMIT_SETTINGS.values()}
        router_urls = {}
        for workflow_name in workflow_names(self.workspace):

            def qualify(name, workflow_name=workflow_name):
                return qualified_name(workflow_name, name)

            config_dir = os.path.join(self.workspace, workflow_name, "config")
            policy, path = _read_config_file(config_dir, "policy")
            if policy is not None:
                rules[workflow_name] = _policy_rules(policy, path, qualify)
                try:
                    workflow_limits = governance.parse_limits(policy, path)
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
                for key, value in workflow_limits.items():
                    limits[key][workflow_name] = value
            scaling, _ = _read_config_file(config_dir, "scaling")
            if scaling and scaling.get("scaling") is not None:
                scaling_policies[workflow_name] = scaling["scaling"]
            entries, path = _read_config_file(config_dir, "llms")
            max_cost = (entries or {}).pop("max_cost_per_request", None)
            if max_cost is not None:
                if not llms._is_number(max_cost) or max_cost <= 0:
                    raise RuntimeError(
                        f"{path}: max_cost_per_request must be a positive number"
                    )
                budgets[MAX_COST_PER_REQUEST_KEY][workflow_name] = max_cost
            on_max_cost = (entries or {}).pop("on_max_cost", None)
            if on_max_cost is not None:
                single = isinstance(on_max_cost, dict) and len(on_max_cost) == 1
                model = on_max_cost.get("switch_model") if single else None
                approve_amount = on_max_cost.get("ask") if single else None
                if (
                    on_max_cost not in ("stop", "ask")
                    and not (isinstance(model, str) and model)
                    and not (llms._is_number(approve_amount) and approve_amount > 0)
                ):
                    raise RuntimeError(
                        f"{path}: on_max_cost must be stop, ask, {{ask: <USD>}} or "
                        "{switch_model: <model id>}"
                    )
                budgets[ON_MAX_COST_KEY][workflow_name] = json.dumps(
                    {"action": "switch_model", "model": model}
                    if model
                    else {"action": "ask", "approve_amount": approve_amount}
                    if approve_amount
                    else {"action": on_max_cost}
                )
            workflow, _ = _read_config_file(config_dir, "workflow_config")
            if workflow.get("router"):
                router_urls[workflow_name] = {
                    "url": workflow["router"]["url"],
                    "picks": workflow["router"].get("picks", list(ROUTER_PICKS)),
                    "workflow_group_id": str(self.config.get("workflow_group_id")),
                }
            agents = [spec["name"] for spec in workflow.get("agents") or []]
            for name, entry in (entries or {}).items():
                _merge_llm_entry(llm_entries, name, entry, qualify, path, agents)
            document, path = _read_config_file(config_dir, "prompts")
            if document is not None:
                _live_prompts(document, path)
                prompts = prompts or {"prompts": {}}
                for name, versions in (document.get("prompts") or {}).items():
                    prompts["prompts"][qualify(name)] = versions
            document, path = _read_config_file(config_dir, "governance")
            if document is not None:
                # Seeds governance:config per agent; a SET would overwrite edits made through the API.
                env = {
                    **read_dotenv(os.path.join(self.workspace, workflow_name, ".env")),
                    **os.environ,
                }
                try:
                    agents = governance.parse(expand_env_value(document, env))
                except ValueError as exc:
                    raise RuntimeError(f"{path}: {exc}") from exc
                governance_seed = governance_seed or {"agents": {}}
                for name, agent_rules in agents.items():
                    if "requires" in agent_rules:
                        agent_rules["requires"] = [
                            qualify(agent) for agent in agent_rules["requires"]
                        ]
                    governance_seed["agents"][qualify(name)] = agent_rules
        # The gateway prices and caps a call by its model's one entry, so a second name
        # for the same model, in this workflow or another, would be silently dropped.
        names_by_model = {}
        for name, entry in llm_entries.items():
            if not entry.get("model_id"):
                continue
            other = names_by_model.setdefault(
                llms.normalize_model_id(entry["model_id"]), name
            )
            if other != name:
                raise RuntimeError(
                    f"llms.yaml entries {other} and {name} name the same model, "
                    f"{entry['model_id']}; use one name for it in every workflow."
                )
        # The gateway would refuse every LLM call over a malformed one; fail the deploy.
        try:
            llms.index_llms(llm_entries)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        payloads = {
            "scaling:config": json.dumps({"workflows": scaling_policies}, default=str),
            "llms:config": json.dumps(llm_entries, default=str),
            ROUTER_URLS_KEY: json.dumps(router_urls),
        }
        live_prompts = None
        if prompts is not None:
            # prompts.yaml only seeds the prompts the CanyonOS API stores and publishes.
            payloads["prompts:yaml"] = json.dumps(prompts, default=str)
            live_prompts = _live_prompts(prompts, "prompts.yaml")
        return rules, payloads, live_prompts, governance_seed, budgets, limits

    def _write_policies(
        self, rules, payloads, live_prompts, governance_seed, budgets, limits
    ):
        """Publish each workflow's policy rules and request limits, LiteLLM's prices,
        and each config file under its key, to every host Redis, and seed each
        workflow's max cost per request and on_max_cost here where the CanyonOS API has
        not set one; the poll copies them to the other machines."""
        targets = list(self.machine_redis.values()) or [self.redis]
        rules_json = json.dumps(rules)
        prices_json = json.dumps(self.llm_prices)
        for redis_client in targets:
            redis_client.set(self.POLICY_RULES_KEY, rules_json)
            redis_client.set(pricing.LLM_PRICES_KEY, prices_json)
            # A file removed since the last publish must not leave its old config behind.
            for stale in set(redis_client.smembers(self.CONFIG_FILES_KEY)) - set(
                payloads
            ):
                redis_client.delete(stale)
            for key, payload in payloads.items():
                redis_client.set(key, payload)
            redis_client.delete(self.CONFIG_FILES_KEY)
            redis_client.sadd(self.CONFIG_FILES_KEY, *payloads)
            # The files decide the limits: a workflow that sets none gets the default.
            pipe = redis_client.client.pipeline(transaction=True)
            for key, values in limits.items():
                pipe.delete(key)
                if values:
                    pipe.hset(key, mapping=values)
            pipe.execute()
        for key, values in budgets.items():
            for workflow_name, value in values.items():
                self.redis.client.hsetnx(key, workflow_name, value)
        # Only an empty prompts:config: once the API has published, its prompts are kept.
        if live_prompts is not None:
            self.redis.set(
                "prompts:config", json.dumps({"prompts": live_prompts}), nx=True
            )
        if governance_seed is not None:
            self._seed_governance(governance_seed)

        logger.info(
            "Policy rules and %d config file(s) written to %d Redis instance(s): rules "
            "for %d workflow(s)",
            len(payloads),
            len(targets),
            len(rules),
        )

    def _seed_governance(self, governance_seed):
        """Add governance.yaml's rules for every agent governance:config lacks; the
        rules set through the CanyonOS API for the others stay."""
        stored = self.redis.get(governance.CONFIG_KEY)
        try:
            existing = json.loads(stored or "null")
            governance.parse(existing or {})
        except ValueError:
            # Every Local Controller would ignore an unreadable key; reseeding recovers it.
            logger.warning(
                "governance:config is unreadable; reseeding it from governance.yaml."
            )
            existing = None
        self.redis.set(
            governance.CONFIG_KEY,
            json.dumps(governance.seed(existing, governance_seed, time.time())),
        )

    def _workflow_ids(self):
        """Each workflow's workflow_id, by its name, from workflow_group.yaml's `workflows:`."""
        return {
            name: entry["workflow_id"]
            for name, entry in (self.config.get("workflows") or {}).items()
        }

    # Only relevant for demo purposes
    def _write_identity(self):
        """Publish the workflow group's id and each workflow's name, by its workflow_id, to
        every machine's Redis, where the CanyonOS API reads them."""
        payload = {
            "workflow_group_id": str(self.config.get("workflow_group_id")),
            "workflows": json.dumps(
                {
                    workflow_id: name
                    for name, workflow_id in self._workflow_ids().items()
                }
            ),
        }
        targets = list(self.machine_redis.values()) or [self.redis]
        for redis_client in targets:
            redis_client.hset_multiple(IDENTITY_KEY, payload)

        logger.info(
            "Identity (workflow group %s) published to %d Redis instance(s).",
            payload["workflow_group_id"],
            len(targets),
        )

    def _write_api_key_hash(self):
        """Publish the hash of the machine's API key this deploy set, or "" when it set
        none, to every machine's Redis, where the CanyonOS API reads it."""
        api_key_hash = api_key_hash_from_env(os.environ)
        targets = list(self.machine_redis.values()) or [self.redis]
        for redis_client in targets:
            redis_client.set(API_KEY_HASH_KEY, api_key_hash)

        if api_key_hash:
            logger.info("API key hash published to %d Redis instance(s).", len(targets))
        else:
            logger.warning(
                "No API key is set: the workflows answer anyone. Published to %d "
                "Redis instance(s).",
                len(targets),
            )

    # The reconciler publishes the routing table (its keys are in canyonos_shared.routing);
    # nothing here writes it.

    def get_machine_redis(self, host):
        """Get the RedisClient for a specific machine."""
        return self.machine_redis.get(host)

    # ------------------------------------------------------------------ #
    #  Redis container management                                         #
    # ------------------------------------------------------------------ #

    def _redis_container_running(self, container_name, host):
        """Whether a Redis container by this name exists and is running."""
        inspect = self._run_cmd(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
            host,
        )
        return inspect.returncode == 0 and inspect.stdout.strip() == "true"

    def _redis_container_serves_port(self, container_name, host, redis_port):
        """Whether the Redis container is serving this port."""
        result = self._run_cmd(
            ["docker", "port", container_name, f"{redis_port}/tcp"], host
        )
        return result.returncode == 0

    def _probe_redis(self, host, connect_host, redis_port):
        """How a Redis already running on this machine answers the workflow group's password
        within 5 seconds: `REDIS_ANSWERS`, `REDIS_REFUSES_PASSWORD`, or `REDIS_SILENT`
        when it never answers."""
        try:
            probe = RedisClient(host=connect_host, port=redis_port)
            _wait_for_redis(probe, host, redis_port, timeout=5, interval=1)
        except TimeoutError as e:
            if isinstance(e.__cause__, AuthenticationError):
                return REDIS_REFUSES_PASSWORD
            return REDIS_SILENT
        return REDIS_ANSWERS

    def _launch_redis_containers(self):
        """Launch this machine's Redis container, reusing one that's already healthy.
        A machine in the pool gets its Redis when the reconciler starts it. A Redis an
        older CanyonOS started, with no users, is replaced, and its keys moved to the new
        one; should that fail, it is put back as it was."""
        old = self._take_down_old_redis()
        try:
            self._launch_redis_container()
        except SystemExit:
            if old:
                self._stop_redis_containers(launched_only=True)
                self._put_back_old_redis(*old[:2])
            raise
        if old:
            self._move_old_redis_keys(*old)

    def _take_down_old_redis(self):
        """When an older CanyonOS started this machine's Redis, read its keys, then stop
        it and keep it under another name until its keys are in the new Redis.
        Returns (container name, kept name, keys), or None for any other Redis."""
        host = "localhost"
        container_name = redis_container_name(host)

        def run(cmd):
            return self._run_cmd(cmd, host)

        if not self._redis_container_running(container_name, host):
            return None
        old = redis_upgrade.old_redis(container_name, run)
        if old is None:
            return None
        deployment = os.environ.get(DOCKER_PROJECT_ENV, "<deployment>")
        cannot_move = (
            f"Redis container {container_name} was started by an older CanyonOS, and "
            "CanyonOS could not move its data to a new Redis: {}. It still runs as "
            f"before. `canyonos stop {deployment}` removes it, and its data is lost."
        )
        logger.warning(
            "Redis container %s was started by an older CanyonOS. Moving its data "
            "to a new Redis.",
            container_name,
        )
        try:
            source = redis_upgrade.client(old, _redis_connect_host(host))
            keys = redis_upgrade.read_keys(source)
        except Exception as e:
            logger.critical(cannot_move.format(e))
            sys.exit(1)
        kept_name = f"{container_name}-before-upgrade"
        # Stopped, it frees its name and port for the new Redis and writes nothing more.
        for cmd in (
            ["docker", "stop", "-t", "60", container_name],
            ["docker", "rename", container_name, kept_name],
        ):
            result = run(cmd)
            if result.returncode != 0:
                run(["docker", "start", container_name])
                logger.critical(cannot_move.format(result.stderr.strip()))
                sys.exit(1)
        return container_name, kept_name, keys

    def _put_back_old_redis(self, container_name, kept_name):
        """Start again the Redis _take_down_old_redis stopped, under its own name."""
        for cmd in (
            ["docker", "rename", kept_name, container_name],
            ["docker", "start", container_name],
        ):
            result = self._run_cmd(cmd, "localhost")
            if result.returncode != 0:
                logger.critical(
                    "Could not start again Redis container %s, which an older "
                    "CanyonOS started; its data is in the stopped container %s: %s",
                    container_name,
                    kept_name,
                    result.stderr.strip(),
                )
                return
        logger.critical(
            "Redis container %s was started by an older CanyonOS. It runs again as "
            "before, with its data.",
            container_name,
        )

    def _move_old_redis_keys(self, container_name, kept_name, keys):
        """Write the keys of the old Redis to the new one, then remove the old one. On a
        failure, remove the new Redis and put the old one back."""
        host = "localhost"
        target = redis.Redis(
            host=_redis_connect_host(host),
            port=self.redis_ports[host],
            **connection_options(),
        )
        try:
            redis_upgrade.write_keys(target, keys)
        except Exception as e:
            logger.critical(
                "Could not move the data of Redis container %s, which an older "
                "CanyonOS started, to the new Redis: %s",
                container_name,
                e,
            )
            self._stop_redis_containers()
            self._put_back_old_redis(container_name, kept_name)
            sys.exit(1)
        logger.info(
            "Moved %d keys from the Redis an older CanyonOS started to the new Redis.",
            len(keys),
        )
        # A collector the older CanyonOS started signs in with the old password; the
        # next step starts one with its own user.
        self._run_cmd(["docker", "rm", "-f", metrics_container_name(host)], host)
        result = self._run_cmd(["docker", "rm", "-v", kept_name], host)
        if result.returncode != 0:
            logger.warning(
                "Could not remove the old Redis container %s: %s. Remove it with "
                "`docker rm -v %s`.",
                kept_name,
                result.stderr.strip(),
                kept_name,
            )

    def _launch_redis_container(self):
        """Launch this machine's Redis container, reusing one that's already healthy."""
        host = "localhost"
        redis_port = self.config.get("redis", {}).get("port", default_redis_port())
        container_name = redis_container_name(host)
        connect_host = _redis_connect_host(host)
        # Agents on other machines keep each request's budget here.
        private_ip = private_ip_for_other_machines(self)

        running = self._redis_container_running(container_name, host)
        # Without this the ping below could be answered by an unrelated Redis
        # on that port, and the GC would adopt it as its own.
        if running and not self._redis_container_serves_port(
            container_name, host, redis_port
        ):
            logger.critical(
                "Redis container %s on %s is not serving port %d. Remove it "
                "with `docker rm -f %s`, or change `redis.port` in "
                "workflow_config.yaml.",
                container_name,
                host,
                redis_port,
                container_name,
            )
            sys.exit(1)

        if running:
            answer = self._probe_redis(host, connect_host, redis_port)
            if answer == REDIS_REFUSES_PASSWORD:
                deployment = os.environ.get(DOCKER_PROJECT_ENV, "<deployment>")
                logger.critical(
                    "Redis container %s on %s holds another password than this "
                    "workflow group's. Run `canyonos stop %s` to remove the old Redis, then "
                    "deploy again.",
                    container_name,
                    host,
                    deployment,
                )
                sys.exit(1)
            if answer == REDIS_SILENT:
                logger.critical(
                    "Redis container %s on %s is running but not answering on "
                    "port %d. Remove it with `docker rm -f %s` and redeploy.",
                    container_name,
                    host,
                    redis_port,
                    container_name,
                )
                sys.exit(1)
            ports = self._run_cmd(
                ["docker", "port", container_name, f"{redis_port}/tcp"], host
            )
            if private_ip and f"{private_ip}:{redis_port}" not in ports.stdout:
                deployment = os.environ.get(DOCKER_PROJECT_ENV, "<deployment>")
                logger.critical(
                    "Redis container %s on %s is not published on %s, so agents on "
                    "other machines can't reach their requests' budgets. Run "
                    "`canyonos stop %s` to remove the old Redis, then deploy again.",
                    container_name,
                    host,
                    private_ip,
                    deployment,
                )
                sys.exit(1)
            logger.info(
                "Reusing existing Redis container %s on %s", container_name, host
            )
        else:
            # Redis listens on the declared port inside the container too, so
            # agents reaching it by container name over the workflow group's network use
            # the same number the host does.
            cmd = [
                "docker",
                "run",
                "-d",
                *docker_group_label_args(),
                "--name",
                container_name,
                "--network",
                docker_group(),
                *resource_limit_args(),
                "-p",
                f"127.0.0.1:{redis_port}:{redis_port}",
                *(
                    ["-p", f"{private_ip}:{redis_port}:{redis_port}"]
                    if private_ip
                    else []
                ),
            ]
            try:
                cmd += redis_run_args(host, lambda c: self._run_cmd(c, host))
                with (
                    internal_ca.certificate_env_file_args(
                        [
                            container_name,
                            connect_host,
                            *([private_ip] if private_ip else []),
                        ]
                    ) as certificate_args,
                    redis_users.acl_env_file_args() as user_args,
                ):
                    result = self._run_cmd(
                        [
                            *cmd,
                            *certificate_args,
                            *user_args,
                            REDIS_IMAGE,
                            *redis_server_command(
                                redis_port, tls=internal_ca.available()
                            ),
                        ],
                        host,
                    )
            except FileNotFoundError:
                logger.critical(
                    "Docker is not installed or not in PATH. Cannot launch Redis."
                )
                self._stop_redis_containers()
                sys.exit(1)
            except Exception as e:
                logger.critical("Failed to launch Redis on %s: %s", host, e)
                self._stop_redis_containers()
                sys.exit(1)

            if result.returncode != 0:
                if is_port_conflict(result.stderr):
                    # A publish failure leaves the fixed-name container in
                    # `Created` state -- remove it, or the next deploy fails
                    # on the name instead of reporting the real problem.
                    self._run_cmd(["docker", "rm", "-f", "-v", container_name], host)
                    if "port" in (self.config.get("redis") or {}):
                        advice = (
                            "Free it, or change `redis.port` in workflow_config.yaml "
                            "or delete it so CanyonOS picks a free port."
                        )
                    else:
                        # The CLI picked it free and unclaimed: something outside
                        # CanyonOS took it since.
                        advice = "Deploy again, and CanyonOS picks another."
                    logger.critical(
                        "Redis port %d on %s is already in use. %s",
                        redis_port,
                        host,
                        advice,
                    )
                else:
                    logger.critical(
                        "Failed to launch Redis on %s: %s",
                        host,
                        result.stderr.strip(),
                    )
                self._stop_redis_containers()
                sys.exit(1)

            logger.info(
                "Launched Redis container %s on %s:%d",
                container_name,
                host,
                redis_port,
            )
            self.launched_redis.add(host)
        self._adopt_local_redis(container_name, redis_port)

    def _adopt_local_redis(self, container_name, redis_port):
        """Make this machine's Redis, `container_name` on `redis_port`, this controller's
        and its primary client once it answers; exits the process if it never does. Used
        for the Redis container and, on venv, the Redis process."""
        host = "localhost"
        connect_host = _redis_connect_host(host)
        # Launched or reused, such as by a restarted Global Controller, a stop removes it.
        self.redis_containers[host] = container_name
        self.redis_ports[host] = redis_port

        # Create a RedisClient for this machine
        redis_client = RedisClient(host=connect_host, port=redis_port)
        try:
            _wait_for_redis(redis_client, host, redis_port)
        except TimeoutError as e:
            logger.critical("%s", e)
            sys.exit(1)
        self.machine_redis[host] = redis_client
        # Update the primary redis client to the local machine's Redis
        self.redis = redis_client

        logger.info(
            "Redis ready on %d machine(s); %d owned by this controller.",
            len(self.machine_redis),
            len(self.redis_containers),
        )

    def _launch_metrics_collectors(self):
        """Start this machine's metrics collector as a sibling container, from this
        Global Controller's own image. The reconciler starts each other machine's, with
        its Redis (see MachineProvisioner._start_machine).

        Best-effort and idempotent, mirroring _launch_redis_containers: a collector
        already running is reused; a launch failure is logged, not fatal.
        """
        container_name = start_local_metrics_collector(self)
        if container_name:
            self._metrics_collectors["localhost"] = container_name

    def _stop_metrics_collectors(self):
        """Stop and remove the machine metrics collector container."""
        for host, container_name in self._metrics_collectors.items():
            try:
                self._run_cmd(["docker", "rm", "-f", container_name], host)
            except Exception as e:
                logger.warning("Failed to stop metrics collector on %s: %s", host, e)
        self._metrics_collectors.clear()

    def _stop_redis_containers(self, launched_only=False):
        """Stop and remove all Redis containers owned by this controller, and their data.
        With `launched_only`, for a startup that failed: only those this process
        started, and their data volumes stay, so a Redis reused from the last run and
        what an earlier one kept survive a failed redeploy."""
        failures = []
        for host, container_name in list(self.redis_containers.items()):
            if launched_only and host not in self.launched_redis:
                continue
            errors = []
            # -v: the image's VOLUME /data leaves an anonymous volume no later
            # Redis reuses.
            for action, flags in (("stop", []), ("rm", ["-v"])):
                try:
                    result = self._run_cmd(
                        ["docker", action, *flags, container_name], host
                    )
                    if (
                        result.returncode != 0
                        and "no such container" not in (result.stderr or "").lower()
                    ):
                        errors.append(
                            f"docker {action} exited with code {result.returncode}: {(result.stderr or '').strip()}"
                        )
                except Exception as e:
                    errors.append(f"docker {action}: {e}")
            if not errors and not launched_only:
                # Its data goes with it: the next deploy starts from an empty Redis.
                try:
                    failure = remove_redis_volume(
                        host, lambda c, host=host: self._run_cmd(c, host)
                    )
                except Exception as e:
                    failure = f"docker volume rm: {e}"
                if failure:
                    errors.append(failure)
            if errors:
                detail = f"Redis {container_name} on {host}: " + "; ".join(errors)
                failures.append(detail)
                logger.warning("Failed to fully stop %s", detail)
            else:
                self.redis_containers.pop(host, None)
                self.launched_redis.discard(host)
                self.machine_redis.pop(host, None)
                logger.info("Stopped Redis %s on %s", container_name, host)
        return failures

    # ------------------------------------------------------------------ #
    #  Startup health check                                               #
    # ------------------------------------------------------------------ #

    def _wait_for_healthy(self, timeout=CONTROLLER_READY_TIMEOUT_SECONDS, interval=0.5):
        """
        Block until all controllers report healthy in Redis, or fail the deploy.

        A replica that exists but never reports healthy is fatal, as is one left
        with no record at all because its launch failed, and one that
        reports a terminal status ("failed", "stopped") is fatal at once: the
        rest of the timeout would be dead time before a verdict already decided,
        during which the reconciler may replace the container holding the cause.

        Args:
            timeout:  Maximum seconds to wait.
            interval: Seconds between checks.
        """
        expected = {
            agent_spec["name"]: state.get_desired(
                self.redis, agent_spec["name"], agent_spec["replicas"]
            )
            for agent_spec in self.agent_specs
        }
        total = sum(expected.values())

        started = time.time()
        deadline = started + timeout
        ready = set()
        pending = []
        healthy = {}

        logger.info(
            "Waiting for %d replica(s) to become healthy (timeout=%ds)...",
            total,
            timeout,
        )

        while True:
            replicas = list_replicas(self.redis)
            pending = []
            healthy = {}
            for replica in replicas:
                name = replica["agent_name"]
                machine_redis = self.orchestrator.machine_redis_for_replica(replica)
                # Unique per replica; local ones all share localhost and port 50051.
                address = replica["address"]
                status = machine_redis.get(f"controller:{address}:status")
                if status == "healthy":
                    healthy[name] = healthy.get(name, 0) + 1
                    if address not in ready:
                        logger.info("Controller %s (%s) is ready.", name, address)
                        self._last_status[address] = "healthy"
                        ready.add(address)
                else:
                    pending.append((replica, status))

            if all(healthy.get(name, 0) >= want for name, want in expected.items()):
                return
            # Before this run's reconciler starts a pass, the errors may be an earlier deploy's.
            reconciler_ran = (
                float(self.redis.get(state.HEARTBEAT_KEY) or 0) > self._reconciler_since
            )
            # The reconciler retries a failed launch, but the deploy fails at once with its reason.
            launch_errors = {
                name: error
                for name, error in self.redis.hgetall(state.LAUNCH_ERRORS_KEY).items()
                if reconciler_ran and healthy.get(name, 0) < expected.get(name, 0)
            }
            if launch_errors:
                raise RuntimeError(
                    "; ".join(
                        f"{name} could not start: {error}"
                        for name, error in launch_errors.items()
                    )
                )
            terminal = [
                (replica, status)
                for replica, status in pending
                if status in _TERMINAL_STATUSES
            ]
            if terminal or time.time() >= deadline:
                break
            time.sleep(interval)

        waited = int(time.time() - started)
        for replica, status in pending:
            logger.warning(
                "Controller %s (%s) is %s after %ds.",
                replica["agent_name"],
                replica["address"],
                status or "not ready",
                waited,
            )

        short = {
            name: (healthy.get(name, 0), want)
            for name, want in expected.items()
            if healthy.get(name, 0) < want
        }
        for name, (have, want) in short.items():
            logger.warning(
                "Agent %s has %d/%d healthy replica(s) after %ds.",
                name,
                have,
                want,
                waited,
            )
        # A replica with no record at all failed to launch; an unfinished record may still be launching.
        recorded = Counter(
            self.redis.hgetall(key).get("agent_name")
            for key in self.redis.scan_keys("agent_instance:*")
        )
        failing = {replica["agent_name"] for replica, _ in pending}
        failed = {
            name: (have, want)
            for name, (have, want) in short.items()
            if name in failing or recorded[name] < want
        }
        if not failed:
            return

        # The cause (e.g. an adapter's ModuleNotFoundError) exists only inside the
        # container, which teardown removes. After a terminal status the others' logs
        # hold nothing yet; a timeout shows every laggard.
        for replica, status in terminal or pending:
            if replica["agent_name"] in failed:
                dump_container_log(replica, status, self.orchestrator.replica_log_tail)

        summary = ", ".join(
            f"{name} {have}/{want}" for name, (have, want) in failed.items()
        )
        machine_errors = self.redis.hgetall(state.MACHINE_ERRORS_KEY)
        raise RuntimeError(
            f"Agent replica(s) failed to become healthy within {waited}s: {summary}"
            + "".join(
                f"; machine type {machine_type} could not start: {error}"
                for machine_type, error in machine_errors.items()
            )
        )

    # ------------------------------------------------------------------ #
    #  Polling loop                                                       #
    # ------------------------------------------------------------------ #

    def run(self):
        """Start the daemon polling loop."""
        self.running = True
        logger.info(
            "Global controller started, polling every %ds...", self.poll_interval
        )
        try:
            while self.running:
                # First, so a Redis that came back empty gets the functions agents call
                # before the slower steps below run (redis_client.FUNCTION_WAIT_SECONDS).
                self._keep_functions_loaded()
                try:
                    self._poll_controllers()
                except Exception as e:
                    logger.warning("Polling loop encountered an error: %s", e)
                try:
                    self._sync_api_edits()
                except Exception as e:
                    logger.warning("API edit sync encountered an error: %s", e)
                try:
                    self._apply_scaling()
                except Exception as e:
                    logger.warning("Scaling policy encountered an error: %s", e)
                # After scaling, so scaling's stale sample cannot add to a count just restored.
                try:
                    self._apply_stops()
                except Exception as e:
                    logger.warning(
                        "Applying stopped agents encountered an error: %s", e
                    )
                self._cleanup_ready.set()
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            self.stop()

    def _keep_functions_loaded(self):
        """Load the function library agents call (redis_client.FUNCTION_LIBRARY) into
        each machine's Redis that lacks it, such as one that came back empty."""
        clients = {id(c): c for c in (self.redis, *self.machine_redis.values()) if c}
        # Redis clients known to hold this code: each poll only checks that the
        # library is still there, without reading its code.
        current = self.__dict__.setdefault("_functions_current", set())
        for key, redis_client in clients.items():
            try:
                if key in current and holds_functions(redis_client.client):
                    continue
                current.discard(key)
                if load_functions(redis_client.client):
                    logger.info(
                        "Loaded the function library into a Redis that lacked it."
                    )
                current.add(key)
            except Exception as e:
                current.discard(key)
                logger.warning("Could not load the Redis function library: %s", e)

    def _sync_api_edits(self):
        """Copy edits made through the CanyonOS API to prompts:config, max cost per request and on_max_cost
        from this Redis to the other machines' Redis."""
        payload = self.redis.get("prompts:config")
        budgets = {
            key: self.redis.hgetall(key)
            for key in (MAX_COST_PER_REQUEST_KEY, ON_MAX_COST_KEY)
        }
        for redis_client in self.machine_redis.values():
            # Writing the snapshot back to its source would clobber an edit saved since the read.
            if redis_client is self.redis:
                continue
            if payload is not None:
                redis_client.set("prompts:config", payload)
            for key, values in budgets.items():
                # One transaction, so no reader sees the hash between delete and refill.
                pipe = redis_client.client.pipeline()
                pipe.delete(key)
                if values:
                    pipe.hset(key, mapping=values)
                pipe.execute()

    def _poll_controllers(self):
        """
        Check the health of each registered controller replica via its machine's Redis.
        Also retrieves the request calls made in each replica.
        """
        # Prevents a process from restarting if a deliberate kill-cmd happens
        if self.running:
            otel_collector.run(self.process_supervisor, self._collector_destinations)
            self.orchestrator.restart_stalled_reconciler(self.process_supervisor)
            self.process_supervisor.check_and_respawn()

        # Polled in parallel, one replica's slow Redis round-trip no longer
        # gates every other replica's poll.
        replicas = list_replicas(self.redis)
        self.remove_unused_redis_clients(replicas)
        replica_samples = []
        if replicas:
            with ThreadPoolExecutor(max_workers=len(replicas)) as executor:
                replica_samples = list(executor.map(self._poll_one_replica, replicas))

        self._send_telemetry_per_host()
        if self._process_logs is not None:
            try:
                self._process_logs.store()
            except Exception as e:
                logger.warning(
                    "Failed to store the Global Controller's logs (non-fatal): %s", e
                )

        # Machine-level metrics are per-host, so they're read once per host here rather
        # than inside the per-replica loop above (N replicas on a box would otherwise
        # re-read and re-write the same machine sample N times).
        self.orchestrator.poll_machine_metrics()
        # A draining replica is on its way out, so it must not count towards scaling.
        self._record_agent_samples(
            [
                sample
                for replica, sample in zip(replicas, replica_samples)
                if sample and "draining_at" not in replica
            ]
        )

    def _send_telemetry_per_host(self):
        """Store the futures' telemetry from each machine's Redis, once per poll.

        Telemetry lives in the machine's Redis, not in a replica: polled per replica,
        every replica on a machine would scan and store the same futures again. Hosts
        are read in parallel, like _poll_machine_metrics, so a slow one does not hold
        up the others.
        """
        # No machine Redis (Kubernetes: every replica writes to the workflow group's): this one.
        hosts = dict(self.machine_redis) or {"workflow_group": self.redis}
        # Futures already stored finished, per host, so a poll reads only those still
        # running or new. One set per host: the threads share nothing.
        finished = self.__dict__.setdefault("_finished_futures", {})
        for host in list(finished):
            if host not in hosts:
                del finished[host]
        for host in hosts:
            finished.setdefault(host, set())
        # The last log entry stored of each running call, per host (see send_telemetry).
        log_cursors = self.__dict__.setdefault("_log_cursors", {})
        for host in list(log_cursors):
            if host not in hosts:
                del log_cursors[host]
        for host in hosts:
            log_cursors.setdefault(host, {})
        if not hosts:
            return

        def send(host):
            try:
                send_telemetry(
                    hosts[host],
                    self.config.get("workflow_group_id"),
                    self._workflow_ids(),
                    finished=finished[host],
                    log_cursors=log_cursors[host],
                )
            except Exception as e:
                logger.warning(
                    "Failed to store telemetry for host %s (non-fatal): %s", host, e
                )
            # Kept apart, so a failure in one does not hold up the other.
            try:
                store_replica_output(
                    hosts[host],
                    self.config.get("workflow_group_id"),
                    self._workflow_ids(),
                )
            except Exception as e:
                logger.warning(
                    "Failed to store replica output for host %s (non-fatal): %s",
                    host,
                    e,
                )

        with ThreadPoolExecutor(max_workers=len(hosts)) as executor:
            list(executor.map(send, hosts))

    def _poll_machine_metrics(self):
        """Read each machine's metrics hash from its own Redis (written by its
        collector, see start_metrics_collector): this machine's, and every
        other machine the reconciler started, whether or not replicas run on it.
        Persist each as one time-series row in metrics_waiting. Best-effort: a hash not
        written yet or an unreachable Redis is skipped, never fatal.
        """
        hosts = ["localhost"]
        try:
            for key in self.redis.scan_keys("machine_record:*"):
                host = self.redis.hget(key, "private_host")
                if host and not _is_local_host(host) and host not in hosts:
                    hosts.append(host)
        except Exception as e:
            logger.warning("Failed to list machines for metrics (non-fatal): %s", e)
        rows = []
        for host in hosts:
            try:
                machine_redis = (
                    self.redis
                    if host == "localhost"
                    else self.machine_redis_for_replica(
                        {"private_host": host, "redis_port": self.redis_ports.get(host)}
                    )
                )
                metrics = machine_redis.hgetall(machine_metrics_key(host))
            except Exception as e:
                logger.warning(
                    "Failed to read machine metrics from %s (non-fatal): %s", host, e
                )
                continue
            if metrics:
                rows.append(
                    {
                        "kind": "machine",
                        "host": host,
                        "workflow_group_id": self.config.get("workflow_group_id"),
                        "metrics": metrics,
                    }
                )
        if rows:
            try:
                otel_writer.store_metrics(rows)
            except Exception as e:
                logger.warning("Failed to record machine metrics (non-fatal): %s", e)

    def _poll_one_replica(self, replica):
        """Poll and persist one replica's runtime/metrics/health data and return its scaling sample; never raises."""
        try:
            name = replica["agent_name"]
            host = replica["private_host"]
            port = replica["host_port"]
            machine_redis = self.orchestrator.machine_redis_for_replica(replica)
        except Exception as e:
            logger.warning("Failed to poll replica %s: %s", replica, e)
            return

        address = replica["address"]
        status_key = f"controller:{address}:status"
        metrics_key = f"controller:{address}:metrics"

        # Getting metrics from local controllers
        # See LocalController._execute_locally
        metrics = None
        try:
            metrics = machine_redis.hgetall(metrics_key)
            if metrics:
                try:
                    otel_writer.store_metrics(
                        [
                            {
                                "kind": "agent",
                                "replica_id": replica["replica_id"],
                                "agent_name": name,
                                "host": host,
                                "port": port,
                                "workflow_group_id": self.config.get(
                                    "workflow_group_id"
                                ),
                                "workflow_id": self._workflow_ids().get(
                                    name.partition(".")[0]
                                ),
                                "metrics": metrics,
                            }
                        ]
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to write replica metrics row for %s (%s:%s) "
                        "(non-fatal): %s",
                        name,
                        host,
                        port,
                        e,
                    )

        except Exception as e:
            logger.warning(
                "Failed to poll metrics for replica %s (%s:%s): %s",
                name,
                host,
                port,
                e,
            )

        sample = None
        if metrics:
            try:
                sample = self._record_replica_sample(replica, metrics)
            except Exception as e:
                logger.warning(
                    "Failed to record scaling sample for replica %s (%s:%s) "
                    "(non-fatal): %s",
                    name,
                    host,
                    port,
                    e,
                )

        try:
            status = machine_redis.get(status_key) or "unknown"
            prev = self._last_status.get(address)

            if status != prev:
                if status == "healthy":
                    logger.info("Controller %s (%s) is now healthy.", name, address)
                    self._on_controller_healthy(name, host, port)
                else:
                    logger.warning(
                        "Controller %s (%s) status changed: %s -> %s",
                        name,
                        address,
                        prev or "(none)",
                        status,
                    )
                    self._on_controller_unhealthy(name, host, port)
                self._last_status[address] = status
            else:
                # No change — healthy stays quiet, unhealthy stays quiet too
                if status == "healthy":
                    self._on_controller_healthy(name, host, port)
                else:
                    self._on_controller_unhealthy(name, host, port)
        except Exception as e:
            logger.warning(
                "Failed to poll status for replica %s (%s:%s): %s",
                name,
                host,
                port,
                e,
            )
        return sample

    def _record_replica_sample(self, replica, metrics):
        """Record one replica's load for the scaling policy and return the sample."""
        key = contract.replica_key(replica["replica_id"])
        previous = contract.latest(self.redis, key)
        observed_at = contract.now()
        counters = {
            "requests_served": int(metrics.get("canyonos.agent.requests", 0)),
            "full_failures": int(metrics.get("canyonos.agent.failures", 0)),
            "requests_completed": int(
                metrics.get("canyonos.agent.requests.completed", 0)
            ),
            "queue_time_ms_total": int(metrics.get("queue_time_ms_total", 0)),
            "execution_ms_total": int(metrics.get("execution_ms_total", 0)),
        }
        sample = contract.replica_sample(
            agent_name=replica["agent_name"],
            queue_length=int(metrics.get("canyonos.agent.queue.length", 0)),
            **counters,
            requests_per_minute=contract.per_minute(
                previous,
                "requests_completed",
                counters["requests_completed"],
                observed_at,
            ),
            failures_per_minute=contract.per_minute(
                previous, "full_failures", counters["full_failures"], observed_at
            ),
            avg_queue_time_ms=contract.mean_since(
                previous, counters, "queue_time_ms_total", "requests_completed"
            ),
            avg_execution_ms=contract.mean_since(
                previous, counters, "execution_ms_total", "requests_completed"
            ),
            observed_at=observed_at,
        )
        contract.push(self.redis, key, sample)
        return sample

    def _record_agent_samples(self, replica_samples):
        """Roll this poll's replica samples up into one scaling sample per agent."""
        by_agent = {agent_name: [] for agent_name in self.agent_specs_by_name}
        for sample in replica_samples:
            if sample["agent_name"] in by_agent:
                by_agent[sample["agent_name"]].append(sample)

        observed_at = contract.now()
        for agent_name, samples in by_agent.items():
            running = len(samples)
            requests_per_minute = sum(s["requests_per_minute"] for s in samples)
            contract.push(
                self.redis,
                contract.agent_key(agent_name),
                contract.agent_sample(
                    replicas_running=running,
                    replicas_expected=state.get_desired(self.redis, agent_name),
                    queue_length_total=sum(s["queue_length"] for s in samples),
                    requests_per_minute_total=requests_per_minute,
                    requests_per_minute_per_replica=(
                        requests_per_minute / running if running else 0.0
                    ),
                    failures_per_minute=sum(s["failures_per_minute"] for s in samples),
                    avg_queue_time_ms=contract.average(samples, "avg_queue_time_ms"),
                    avg_execution_ms=contract.average(samples, "avg_execution_ms"),
                    observed_at=observed_at,
                ),
            )

    def _set_replicas(self, agent_name, count):
        """Change one agent's replica count without touching the others; the entry point for scaling."""
        if agent_name not in self.agent_specs_by_name:
            logger.warning("Cannot scale unknown agent %s", agent_name)
            return None
        return self.orchestrator.set_replicas(agent_name, count)

    def _apply_stops(self):
        """Hold each agent stopped through the CanyonOS API at 0 replicas, and bring one started
        again back to its configured count."""
        stopped = self.redis.smembers(state.STOPPED_AGENTS_KEY)
        for agent_spec in self.agent_specs:
            name = agent_spec["name"]
            desired = state.get_desired(self.redis, name, None)
            if name in stopped:
                if desired != 0:
                    self._set_replicas(name, 0)
            # Only a stop takes a count to 0: starting counts and min_replicas are at least 1.
            elif desired == 0:
                self._set_replicas(name, agent_spec["replicas"])

    def _apply_scaling(self):
        """Apply the scaling policy's replica changes to each agent's desired count."""
        for agent_name, delta in scaling.scale(self):
            current = state.get_desired(self.redis, agent_name)
            self._set_replicas(agent_name, current + delta)

    def _apply_configured_replicas(self):
        """Reset every agent's replica count to its starting count, at startup and on reload,
        except agents stopped through the API and autoscaled agents that already run."""
        stopped = self.redis.smembers(state.STOPPED_AGENTS_KEY)
        autoscaled = scaling.read_policies(self.redis)
        counts = {}
        for agent_spec in self.agent_specs:
            if agent_spec["name"] in stopped:
                continue
            if (
                agent_spec.get("workflow") in autoscaled
                and state.get_desired(self.redis, agent_spec["name"], None) is not None
            ):
                continue
            counts[agent_spec["name"]] = agent_spec["replicas"]
        self.orchestrator.apply_configured_replicas(counts)

    def _request_reconcile(self, agent_name):
        """Wake the reconciler, without letting a Redis failure break the caller."""
        try:
            state.request_reconcile(self.redis, agent_name)
        except Exception as e:
            logger.warning(
                "Failed to queue a reconcile for %s (its periodic sweep still "
                "covers this): %s",
                agent_name,
                e,
            )

    # ------------------------------------------------------------------ #
    #  Extensibility hooks — override in subclasses                       #
    # ------------------------------------------------------------------ #

    def _on_controller_healthy(self, name, host, port):
        """Called when a controller is detected as healthy."""
        pass

    def _on_controller_unhealthy(self, name, host, port):
        """Called when a controller is unreachable or unhealthy."""
        pass

    def _on_routing_table_updated(self, table):
        """Called after the routing table has been written to Redis."""
        pass

    # ------------------------------------------------------------------ #
    #  Cleanup                                                            #
    # ------------------------------------------------------------------ #

    def _send_call(self, address, payload):
        """Send a call, `payload` as JSON, to the replica at `address` (Execute), and
        return its reply as JSON. ABORTED means the replica could not record that it
        took the call, so it may have: the same send goes to the same replica again,
        and runs there at most once (root_taken_key)."""
        for attempt in range(SEND_CALL_TRIES):
            try:
                reply = self._get_lc_stub(address).Execute(
                    local_controller_pb2.JsonResponse(response=payload), timeout=30
                )
                return reply.response
            except grpc.RpcError as e:
                if (
                    not isinstance(e, grpc.Call)
                    or e.code() != grpc.StatusCode.ABORTED
                    or attempt == SEND_CALL_TRIES - 1
                ):
                    raise
                time.sleep(1)

    def _get_lc_stub(self, address):
        """Get or create a cached gRPC stub for a local controller address."""
        with self._lc_stubs_lock:
            if address not in self._lc_stubs:
                channel = open_channel(address)
                self._lc_stubs[address] = local_controller_pb2_grpc.LocalControllerStub(
                    channel
                )
            return self._lc_stubs[address]

    def _memory_loop(self):
        """Background thread: every poll, watch each machine's Redis memory and make room
        in it when it fills up (redis_memory.py)."""
        while True:
            try:
                self._watch_redis_memory()
            except Exception as e:
                logger.warning("Watching Redis memory encountered an error: %s", e)
            time.sleep(self.poll_interval)

    def _watch_redis_memory(self):
        """Read, publish and record the memory of each machine's Redis, and make room in
        any that is filling up. A span counts as stored once the telemetry poll wrote it
        to the CanyonOS API's database; on Kubernetes, which has none here, only once its
        request is delivered."""
        # No machine Redis (Kubernetes: every replica writes to the workflow group's): this one.
        hosts = dict(self.machine_redis) or {"workflow_group": self.redis}
        finished = self.__dict__.setdefault("_finished_futures", {})
        samples = []
        for host, redis_client in hosts.items():
            guard = self._memory_guards.get(host)
            if guard is None or guard.redis is not redis_client:
                stored = None
                if postgres_writer.API_DATABASE_URL:

                    def stored(host=host):
                        return finished.get(host, set())

                guard = RedisMemoryGuard(
                    host, redis_client, self.poll_interval, stored_futures=stored
                )
                self._memory_guards[host] = guard
            try:
                memory = guard.check()
                if memory is None:
                    continue
                samples.append(
                    {
                        "kind": "redis",
                        "host": host,
                        "workflow_group_id": self.config.get("workflow_group_id"),
                        "metrics": guard.metrics(memory),
                    }
                )
            except Exception as e:
                logger.warning(
                    "Failed to watch the memory of Redis on %s (non-fatal): %s", host, e
                )
        for host in set(self._memory_guards) - set(hosts):
            del self._memory_guards[host]
        if samples:
            try:
                otel_writer.store_metrics(samples)
            except Exception as e:
                logger.warning("Failed to record Redis memory (non-fatal): %s", e)

    def _cleanup_loop(self):
        """Background thread: check open requests against their time limits and their
        root calls' replicas, then clean up, right after each poll tick, or every
        cleanup_interval as a fallback."""
        lost_root_calls = LostRootCalls()
        while True:
            self._cleanup_ready.wait(timeout=self.cleanup_interval)
            self._cleanup_ready.clear()
            clients = list(self.machine_redis.values()) or [self.redis]
            try:
                taken = request_deadlines.check_open_requests(
                    self.redis, clients, self._end_request
                )
            except Exception as e:
                logger.warning("Request time check encountered an error: %s", e)
                taken = None
            try:
                lost_root_calls.check(
                    self.redis,
                    clients,
                    self.poll_interval,
                    self._end_request,
                    taken,
                    send=self._send_call,
                )
            except Exception as e:
                logger.warning("Root call check encountered an error: %s", e)
            try:
                self._trigger_cleanup()
            except Exception as e:
                logger.warning("Cleanup loop encountered an error: %s", e)

    def _end_request(
        self,
        request_id,
        root_id,
        message,
        error_name=REQUEST_TIMED_OUT,
        lost_address=None,
    ):
        """End a request before it finished. Store the failure of its root call in the
        main Redis, marked so that no later result replaces it, and mark the request
        completed. Then fail each question it waits on, at the replica that asked it,
        in the background. `lost_address` is the replica judged lost that had its root
        call: it gets no note. True once the failure is stored."""
        now = time.monotonic()
        if lost_address:
            self._lost_addresses[lost_address] = now
        for address, since in list(self._lost_addresses.items()):
            if now - since > LOST_ADDRESS_SECONDS:
                self._lost_addresses.pop(address, None)
        failure = {
            "failed": 1,
            "error": message,
            "error_name": error_name,
            REQUEST_ENDED_FIELD: 1,
            "finished_at": time.time_ns(),
        }
        try:
            written = write_unless_locked(
                self.redis.client, request_id, ("HSET", f"future:{root_id}", failure)
            )
        except Exception as e:
            logger.warning("Could not end request %s: %s", request_id, e)
            return False
        if written is None:
            # Cleanup locked the request: it already finished.
            return False
        self.redis.sadd("request:completed", request_id)
        for future_id, address in request_end.take_waiting_questions(
            self.redis, request_id
        ):
            # A question listed before questions named their replica: its consumers.
            addresses = (
                [address]
                if address
                else self.redis.smembers(f"future:{future_id}:consumers")
            )
            for consumer in addresses:
                if consumer in self._lost_addresses:
                    continue
                self._question_notes.submit(
                    self._fail_question, consumer, future_id, request_id
                )
        return True

    def _fail_question(self, address, future_id, request_id):
        """Tell the replica at `address` that the question `future_id` it waits on
        failed, since its request ended."""
        note = json.dumps(
            {
                "future_id": future_id,
                "request_id": request_id,
                "failed": 1,
                "error": request_end.QUESTION_NOT_ANSWERED,
                "error_name": REQUEST_FINISHED,
                "finished_at": time.time_ns(),
            }
        )
        try:
            self._get_lc_stub(address).WriteResult(
                local_controller_pb2.JsonResponse(response=note),
                timeout=END_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(
                "Could not tell %s that question %s of request %s failed: %s",
                address,
                future_id,
                request_id,
                e,
            )

    def _clean_undelivered(self, redis_clients, undelivered, stored):
        """Requests whose telemetry has not been delivered for TELEMETRY_WAIT_SECONDS,
        so Redis does not fill up while the OTel Collector is out. Nothing is removed
        before it is stored.

        Where the Global Controller writes the CanyonOS API's database itself (Docker and
        EC2), a request whose records that database already stored (`stored`, from
        deliver_completed_requests) is cleaned up anyway: only the export to the
        collector is missing. It is returned, to be marked delivered. While the database
        does not answer, nothing is cleaned up: the requests stay in Redis, and the
        memory guard (redis_memory.py) frees what is already stored when Redis fills up.

        Where the dashboard gets data only through the collector (Kubernetes), each
        call's input and logs are dropped and its result and other fields kept until
        delivery: returns none."""
        # The database answered: a later outage gets its own warning.
        if stored:
            self._unstored_logged = False
        waiting_since = self.__dict__.setdefault("_undelivered_since", {})
        now = time.monotonic()
        for request_id in list(waiting_since):
            if request_id not in undelivered:
                del waiting_since[request_id]
        overdue = set()
        for request_id in undelivered:
            if (
                now - waiting_since.setdefault(request_id, now)
                >= TELEMETRY_WAIT_SECONDS
            ):
                overdue.add(request_id)
        if not overdue:
            return set()
        if not self.orchestrator.telemetry_only_through_collector:
            cleaned = overdue & stored
            unstored = overdue - stored
            # One warning per database outage, not one per request per poll.
            if unstored and not getattr(self, "_unstored_logged", False):
                logger.warning(
                    "Keeping %d finished request(s) in Redis: their telemetry was not "
                    "delivered in %ds and the CanyonOS API's database does not answer, so "
                    "it is not stored yet.",
                    len(unstored),
                    TELEMETRY_WAIT_SECONDS,
                )
                self._unstored_logged = True
            if cleaned:
                logger.warning(
                    "Cleaning up %d request(s) whose telemetry is stored in the "
                    "CanyonOS API's database but was not sent to the OTel Collector in %ds",
                    len(cleaned),
                    TELEMETRY_WAIT_SECONDS,
                )
                for client in redis_clients:
                    for request_id in cleaned:
                        client.set(f"telemetry:delivered:{request_id}", "1")
            return cleaned
        trimmed = self.__dict__.setdefault("_trimmed_requests", set())
        trimmed &= undelivered
        for request_id in overdue - trimmed:
            for client in redis_clients:
                future_ids = list(client.smembers(f"request:{request_id}:futures"))
                pipe = client.client.pipeline(transaction=False)
                for fid in future_ids:
                    pipe.hexists(f"future:{fid}", "finished_at")
                finished = pipe.execute()
                pipe = client.client.pipeline(transaction=False)
                # A call still running keeps its input and its live log buffer.
                for fid, done in zip(future_ids, finished):
                    if done:
                        pipe.hdel(f"future:{fid}", "args", "logs", "logs_bytes")
                        pipe.delete(f"future:{fid}:logs")
                pipe.execute()
            trimmed.add(request_id)
            logger.warning(
                "Telemetry of request %s was not delivered in %ds: dropped its "
                "inputs and logs from Redis, kept its result",
                request_id,
                TELEMETRY_WAIT_SECONDS,
            )
        return set()

    def _trigger_cleanup(self):
        """Drain completed requests whose futures are gone, and delete every delivered
        one's keys from every machine's Redis. A request is judged on every machine's
        futures, so a machine whose Redis does not answer within its client's timeouts
        (redis_client.timeout_options) ends the cycle before anything is cleaned up on
        any machine; the next cycle tries again."""
        # Falls back to self.redis alone if machine_redis is unset/empty.
        machine_redis_map = getattr(self, "machine_redis", None) or {}
        redis_clients = list(machine_redis_map.values()) or [self.redis]

        completed_by_client = {}
        all_completed = set()
        for client in redis_clients:
            completed = client.smembers("request:completed")
            if completed:
                completed_by_client[client] = completed
                all_completed.update(completed)

        if not all_completed:
            return

        delivered, gone, stored = otel_writer.deliver_completed_requests(
            redis_clients,
            all_completed,
            self.config.get("workflow_group_id"),
            self._workflow_ids(),
        )
        # A request leaves "request:completed" only once its futures are gone on every
        # machine. A cleanup that fails on one leaves them in place there, so the
        # request stays delivered and is cleaned up again next cycle.
        for client, completed in completed_by_client.items():
            to_remove = completed & gone
            if to_remove:
                client.srem("request:completed", *to_remove)
        if gone:
            logger.info("Drained %d cleaned-up request(s)", len(gone))
        delivered |= self._clean_undelivered(
            redis_clients, all_completed - delivered - gone, stored
        )
        if not delivered:
            return

        def clean(client):
            try:
                cleanup_requests(client, delivered)
            except Exception as e:
                logger.warning(
                    "Cleanup of %d request(s) failed on a machine's Redis: %s",
                    len(delivered),
                    e,
                )

        # One round trip per machine, each in its own thread, so a slow Redis does not
        # delay the others' cleanup. The block still waits for every thread, but a Redis
        # that stopped answering fails within its client's timeouts, so it delays the
        # next cycle rather than stopping it.
        with ThreadPoolExecutor(max_workers=len(redis_clients)) as executor:
            list(executor.map(clean, redis_clients))
        logger.info(
            "Cleaned up %d delivered request(s) on %d machine(s)",
            len(delivered),
            len(redis_clients),
        )

    # ------------------------------------------------------------------ #
    #  Replica launching                                                  #
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    #  Shutdown                                                           #
    # ------------------------------------------------------------------ #

    def cleanup(self):
        """Full cleanup — stop all containers and Redis, called on exit."""
        logger.info("Cleaning up all resources...")
        return self.stop()

    def _remove_all_replicas(self, timeout=STOP_TIMEOUT_SECONDS, interval=0.2):
        """Have the reconciler remove every replica and then terminate every machine, then
        forget the endpoint's address. True once none are left."""
        state.set_stopping(self.redis)
        state.request_reconcile(self.redis)
        deadline = time.time() + timeout

        while True:
            try:
                # Unfinished launches too; machines go only once every replica has.
                remaining = self.redis.scan_keys(
                    "agent_instance:*"
                ) + self.redis.scan_keys("machine_record:*")
            except Exception as e:
                logger.warning("Failed to read records while stopping: %s", e)
                return False
            if not remaining:
                self.redis.delete(ADDRESS_KEY, WEBHOOKS_KEY)
                logger.info("All agent replicas and machines removed.")
                return True
            if time.time() >= deadline:
                logger.warning(
                    "Records still in Redis after %ds: %s; the next startup's "
                    "reconcile removes whichever replicas are unhealthy or unfinished, "
                    "and the next stop terminates the machines.",
                    timeout,
                    ", ".join(sorted(remaining)),
                )
                return False
            time.sleep(interval)
            state.set_stopping(self.redis)

    def stop(self):
        """Gracefully shut down the daemon and all agent processes.

        Returns what it could not remove rather than raising: this runs from a
        signal handler and again from atexit, where an exception would skip the
        handler's own exit and then repeat on the way out.
        """
        # A second signal arriving mid-stop must not start a second teardown.
        if self._stopping:
            return []
        self._stopping = True
        self.running = False

        failures = []
        removed = False
        try:
            removed = self.orchestrator.remove_all_replicas()
        except Exception as e:
            failures.append(f"replica removal: {e}")
        # Whatever removes the replicas has to outlive `remove_all_replicas`, so the
        # supervised processes stop only now, and the support services after them.
        try:
            self.process_supervisor.terminate_all()
        except Exception as e:
            failures.append(f"supervised processes: {e}")
        failures += self.orchestrator.stop_support_services(removed and not failures)
        if failures:
            logger.error("Cleanup incomplete:\n- %s", "\n- ".join(failures))
        else:
            logger.info("Global controller shut down.")
        return failures
