# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Every governance decision: which calls to an agent are refused, which wait for a
person's review, and which model its LLM calls switch to, from `policy.yaml`'s rules
and the `governance:config` edited through the CanyonOS API."""

import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone

from canyonos_shared.endpoint import PERSON_AGENT_NAME
from canyonos_shared.failure_codes import (
    DEPENDENCY_DOWN,
    INPUT_TOO_LARGE,
    POLICY_DENIED,
    SPEND_LIMIT,
)
from canyonos_shared.routing import ROUTING_UP_KEY
from canyonos_shared.values import as_text, is_number

POLICY_RULES_KEY = "policy:rules"
CONFIG_KEY = "governance:config"
SPEND_KEY = "governance:spend"
ACTION_KINDS = ("switch_model", "deny", "pause")
# A review gate's bounds: how long a reviewer has to answer, and its group's name.
REVIEW_TIMEOUT_DEFAULT_SECONDS = 3600
REVIEW_TIMEOUT_MIN_SECONDS = 60
REVIEW_TIMEOUT_MAX_SECONDS = 3600
REVIEWERS_MAX_LENGTH = 100

# Each workflow's request limits, by workflow name, from its policy.yaml `limits:`.
MAX_INPUT_BYTES_KEY = "limits:max_input_bytes"
MAX_RUNNING_SECONDS_KEY = "limits:max_running_seconds"
MAX_WAITING_SECONDS_KEY = "limits:max_waiting_seconds"
# How long one question waits for the person's answer, at most max_waiting_seconds.
MAX_QUESTION_SECONDS_KEY = "limits:max_question_seconds"
# How many times a call its replica could not finish reruns elsewhere; unset, it fails.
MAX_RERUNS_KEY = "limits:max_reruns"
DEFAULT_MAX_INPUT_BYTES = 20 * 1024 * 1024
# The largest `max_input_mb` a workflow may set, below the 64 MB gRPC message cap.
MAX_INPUT_MB_CEILING = 50
DEFAULT_MAX_RUNNING_SECONDS = 3600
DEFAULT_MAX_WAITING_SECONDS = 7 * 24 * 3600
DEFAULT_MAX_QUESTION_SECONDS = 3600
# Each `limits:` setting: its Redis hash and its unit in bytes or seconds.
LIMIT_SETTINGS = {
    "max_input_mb": (MAX_INPUT_BYTES_KEY, 1024 * 1024),
    "max_running_seconds": (MAX_RUNNING_SECONDS_KEY, 1),
    "max_waiting_seconds": (MAX_WAITING_SECONDS_KEY, 1),
    "max_question_seconds": (MAX_QUESTION_SECONDS_KEY, 1),
    "max_reruns": (MAX_RERUNS_KEY, 1),
}
WHOLE_NUMBER_LIMITS = ("max_reruns",)

logger = logging.getLogger(__name__)


def parse_limits(document, path):
    """The `limits:` of a workflow's policy.yaml as {Redis hash: value}, in bytes or
    seconds. Raises ValueError naming the setting when one is unknown, not a positive
    number, or over its ceiling."""
    limits = document.get("limits") if isinstance(document, dict) else None
    if limits is None:
        return {}
    if not isinstance(limits, dict):
        raise ValueError(f"{path}: limits must be a mapping")
    parsed = {}
    for name, value in limits.items():
        if name not in LIMIT_SETTINGS:
            raise ValueError(
                f"{path}: limits.{name} is not a setting; use "
                f"{', '.join(LIMIT_SETTINGS)}"
            )
        if not is_number(value) or value <= 0:
            raise ValueError(f"{path}: limits.{name} must be a positive number")
        if name in WHOLE_NUMBER_LIMITS and value != int(value):
            raise ValueError(f"{path}: limits.{name} must be a whole number")
        if name == "max_input_mb" and value > MAX_INPUT_MB_CEILING:
            raise ValueError(
                f"{path}: limits.max_input_mb can be at most {MAX_INPUT_MB_CEILING}"
            )
        key, unit = LIMIT_SETTINGS[name]
        parsed[key] = max(1, round(value * unit))
    max_question = parsed.get(MAX_QUESTION_SECONDS_KEY)
    max_waiting = parsed.get(MAX_WAITING_SECONDS_KEY, DEFAULT_MAX_WAITING_SECONDS)
    if max_question is not None and max_question > max_waiting:
        set_by = "" if MAX_WAITING_SECONDS_KEY in parsed else ", its default"
        raise ValueError(
            f"{path}: limits.max_question_seconds can be at most "
            f"limits.max_waiting_seconds ({max_waiting}{set_by})"
        )
    return parsed


def workflow_limit(redis, key, workflow, default):
    """The limit in hash `key` for `workflow`, read with the redis-py client `redis`, or
    `default` when the workflow sets none or it can't be read."""
    try:
        value = redis.hget(key, workflow)
        return int(float(as_text(value))) if value is not None else default
    except Exception as exc:
        logger.warning("Using the default for %s: %s", key, exc)
        return default


def question_limit(redis, workflow):
    """How long one question of `workflow` waits for the person's answer, in seconds:
    its max question time, at most its max waiting time. `redis` is a redis-py client."""
    return min(
        workflow_limit(
            redis, MAX_QUESTION_SECONDS_KEY, workflow, DEFAULT_MAX_QUESTION_SECONDS
        ),
        workflow_limit(
            redis, MAX_WAITING_SECONDS_KEY, workflow, DEFAULT_MAX_WAITING_SECONDS
        ),
    )


def max_reruns(redis, agent_name):
    """How many times a call of `agent_name`'s workflow may run again after its replica
    was lost; 0 when the workflow sets none. `redis` is a redis-py client."""
    return workflow_limit(redis, MAX_RERUNS_KEY, agent_name.split(".", 1)[0], 0)


def size_text(size_bytes, rounded=math.ceil):
    """A size as a person reads it, to a tenth of its unit: `20.1 MB`, `10.2 KB`,
    `105 B`. With a limit `rounded` by math.floor, a size over it always reads larger."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    unit, unit_bytes = ("KB", 1024) if size_bytes < 1024**2 else ("MB", 1024**2)
    return f"{rounded(size_bytes * 10 / unit_bytes) / 10:g} {unit}"


def duration_text(seconds):
    """A duration as a person reads it, in its largest whole unit: `1 hour`,
    `90 minutes`, `7 days`, `15 seconds`."""
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


def input_refusal(redis, agent, args):
    """A Refusal when the arguments of a request's root call to `agent` are larger than
    its workflow's max input size; None otherwise. `redis` is a redis-py client."""
    # Compact UTF-8 JSON, as the CanyonOS API measures it.
    size_bytes = len(
        json.dumps(args, separators=(",", ":"), ensure_ascii=False).encode()
    )
    workflow = agent.split(".", 1)[0]
    limit = workflow_limit(
        redis, MAX_INPUT_BYTES_KEY, workflow, DEFAULT_MAX_INPUT_BYTES
    )
    if size_bytes <= limit:
        return None
    return Refusal(
        INPUT_TOO_LARGE,
        f"The input is {size_text(size_bytes)}. Workflow {workflow} accepts at most "
        f"{size_text(limit, math.floor)}.",
    )


@dataclass(frozen=True)
class Refusal:
    error_name: str
    message: str


@dataclass(frozen=True)
class Rules:
    policy: dict
    agents: dict
    spend: dict
    up: frozenset


def _since(value, path):
    """`value` in the UTC form the CanyonOS API stores and validates:
    `2026-10-20T00:00:00.000Z`."""
    if isinstance(value, datetime):
        instant = value
    elif isinstance(value, str):
        try:
            # Python 3.10's fromisoformat does not take the `Z` suffix.
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(
                f"{path}: {value!r} is not an ISO-8601 date-time"
            ) from None
    else:
        raise ValueError(f"{path}: must be an ISO-8601 date-time")
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return _utc_text(instant)


def _utc_text(instant):
    return (
        instant.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _spend_rule(rule, path):
    if not isinstance(rule, dict):
        raise ValueError(f"{path}: must be a mapping")
    above_usd = rule.get("above_usd")
    if not is_number(above_usd) or above_usd <= 0:
        raise ValueError(f"{path}.above_usd: must be a positive number")
    action = rule.get("action")
    if not isinstance(action, dict) or action.get("kind") not in ACTION_KINDS:
        raise ValueError(
            f"{path}.action.kind: must be one of {', '.join(ACTION_KINDS)}"
        )
    if action["kind"] in ("deny", "pause"):
        return {"above_usd": above_usd, "action": {"kind": action["kind"]}}
    model = action.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError(f"{path}.action.model: switch_model needs a model id")
    return {"above_usd": above_usd, "action": {"kind": "switch_model", "model": model}}


def _agent_rules(rules, path):
    if not isinstance(rules, dict):
        raise ValueError(f"{path}: must be a mapping")
    parsed = {}
    if "requires" in rules:
        requires = rules["requires"]
        if not isinstance(requires, list) or not all(
            isinstance(name, str) and name for name in requires
        ):
            raise ValueError(f"{path}.requires: must be a list of agent names")
        parsed["requires"] = list(requires)
    if "spend" in rules:
        parsed["spend"] = _spend_rules(rules["spend"], f"{path}.spend")
    if "review" in rules:
        parsed["review"] = _review_rule(rules["review"], f"{path}.review")
    return parsed


def _spend_rules(spend, path):
    if spend is None:
        return None
    if not isinstance(spend, dict):
        raise ValueError(f"{path}: must be a mapping")
    if not isinstance(spend.get("rules"), list):
        raise ValueError(f"{path}.rules: must be a list")
    parsed = {
        "rules": [
            _spend_rule(rule, f"{path}.rules[{index}]")
            for index, rule in enumerate(spend["rules"])
        ]
    }
    if spend.get("since") is not None:
        parsed["since"] = _since(spend["since"], f"{path}.since")
    return parsed


def _review_rule(review, path):
    """A review gate as stored, its timeout filled in; None when there is none."""
    if review is None:
        return None
    if not isinstance(review, dict):
        raise ValueError(f"{path}: must be a mapping with `reviewers`")
    reviewers = review.get("reviewers")
    if (
        not isinstance(reviewers, str)
        or not reviewers
        or len(reviewers) > REVIEWERS_MAX_LENGTH
    ):
        raise ValueError(
            f"{path}.reviewers: must name a reviewer group in 1 to "
            f"{REVIEWERS_MAX_LENGTH} characters"
        )
    timeout_seconds = review.get("timeout_seconds")
    if timeout_seconds is None:
        timeout_seconds = REVIEW_TIMEOUT_DEFAULT_SECONDS
    elif (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not REVIEW_TIMEOUT_MIN_SECONDS
        <= timeout_seconds
        <= REVIEW_TIMEOUT_MAX_SECONDS
    ):
        raise ValueError(
            f"{path}.timeout_seconds: must be a whole number of seconds from "
            f"{REVIEW_TIMEOUT_MIN_SECONDS} to {REVIEW_TIMEOUT_MAX_SECONDS}"
        )
    return {"reviewers": reviewers, "timeout_seconds": timeout_seconds}


def parse(config):
    """Validate a governance document and return its `agents`, with every `since` in
    the CanyonOS API's UTC form. Raises ValueError naming the offending path."""
    if not isinstance(config, dict):
        raise ValueError("governance.yaml: must be a mapping with an `agents:` mapping")
    agents = config.get("agents")
    if agents is None:
        return {}
    if not isinstance(agents, dict):
        raise ValueError("governance.yaml: agents: must be a mapping of agent names")
    return {
        name: _agent_rules(rules, f"governance.yaml: agents.{name}")
        for name, rules in agents.items()
    }


def seed(existing, from_yaml, now):
    """Merge `governance.yaml` into the stored document per agent: an agent the store
    already has keeps its rules, a new one gets the file's, its spend counted from
    `now`."""
    agents = dict((existing or {}).get("agents") or {})
    for name, rules in from_yaml.get("agents", {}).items():
        if name in agents:
            continue
        rules = dict(rules)
        if rules.get("spend") is not None and "since" not in rules["spend"]:
            rules["spend"] = {
                **rules["spend"],
                "since": _utc_text(datetime.fromtimestamp(now, timezone.utc)),
            }
        agents[name] = rules
    return {"agents": agents}


def _spend(raw):
    """Each agent's USD spend; anything unreadable counts as no spend, so no rule trips."""
    try:
        spend = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(spend, dict):
        return {}
    return {name: float(usd) for name, usd in spend.items() if is_number(usd)}


def _agents(raw, previous):
    """The stored per-agent rules; unreadable ones keep `previous`'s, so a bad API
    write never drops the policy rules loaded beside them."""
    try:
        return parse(json.loads(raw)) if raw else {}
    except ValueError as exc:
        logger.warning("Keeping the previous governance:config: %s", exc)
        return previous.agents if previous is not None else {}


def load(redis, previous=None):
    """One snapshot of every rule, the published spend and the agents with a replica up,
    from a redis-py client. An unreadable `policy:rules` raises ValueError; a missing
    `governance:spend` keeps `previous`'s spend."""
    pipe = redis.pipeline(transaction=False)
    pipe.get(POLICY_RULES_KEY)
    pipe.get(CONFIG_KEY)
    pipe.get(SPEND_KEY)
    pipe.smembers(ROUTING_UP_KEY)
    policy_raw, config_raw, spend_raw, up = pipe.execute()

    return Rules(
        policy=json.loads(policy_raw) if policy_raw else {},
        agents=_agents(config_raw, previous),
        spend=(
            previous.spend
            if spend_raw is None and previous is not None
            else _spend(spend_raw)
        ),
        up=frozenset(as_text(agent) for agent in up),
    )


def _policy_allows(policy, agent, context):
    """Among the rules of the agent's workflow (`policy` holds each workflow's, by name),
    the first, most specific first, whose `match` the request context meets decides; no
    rules allow everything, no matching rule denies."""
    rules = policy.get(agent.split(".", 1)[0]) if isinstance(policy, dict) else None
    if agent == PERSON_AGENT_NAME or not rules:
        return True
    for rule in rules:
        if all(
            context.get(key) == value for key, value in rule.get("match", {}).items()
        ):
            access = rule.get("access", [])
            return access == "all" or agent in access
    return False


def tripped_rule(rules, agent):
    """The spend rule with the highest threshold `agent`'s spend has passed, or None;
    it alone decides, as the CanyonOS API reports it."""
    spend = rules.agents.get(agent, {}).get("spend")
    if not spend:
        return None
    usd = rules.spend.get(agent, 0.0)
    passed = [rule for rule in spend["rules"] if rule["above_usd"] < usd]
    return max(passed, key=lambda rule: rule["above_usd"], default=None)


def _usd(amount):
    return f"{amount:.2f}".rstrip("0").rstrip(".")


def _down(rules, agent, redis):
    """The first agent `agent` requires that has no replica up, or None. The snapshot
    can be a poll behind the reconciler, so a dependency missing from it is looked up
    again in `routing_table:up` when `redis` is given."""
    missing = [
        dependency
        for dependency in rules.agents.get(agent, {}).get("requires", [])
        if dependency not in rules.up
    ]
    if missing and redis is not None:
        try:
            up = {as_text(name) for name in redis.smembers(ROUTING_UP_KEY)}
        except Exception as exc:
            logger.warning(
                "Refusing on the last snapshot of %s: %s", ROUTING_UP_KEY, exc
            )
        else:
            missing = [dependency for dependency in missing if dependency not in up]
    return missing[0] if missing else None


def refuse_call(rules, agent, function, context, redis=None):
    """Why the call to `agent.function` is refused, or None to let it run. `redis` is
    a redis-py client, read only before refusing for a dependency that is down."""
    if not _policy_allows(rules.policy, agent, context):
        return Refusal(
            POLICY_DENIED,
            f"Policy denied the call to {agent}.{function}: no rule in policy.yaml "
            "allows it for this request.",
        )
    dependency = _down(rules, agent, redis)
    if dependency is not None:
        return Refusal(
            DEPENDENCY_DOWN,
            f"{agent} requires {dependency}, which has no healthy replica right now.",
        )
    tripped = tripped_rule(rules, agent)
    if tripped is not None and tripped["action"]["kind"] == "deny":
        since = rules.agents[agent]["spend"].get("since", "the deploy")
        return Refusal(
            SPEND_LIMIT,
            f"{agent} is over its ${_usd(tripped['above_usd'])} cap "
            f"(${rules.spend.get(agent, 0.0):.2f} spent since {since}).",
        )
    return None


def review_for(rules, agent):
    """The review gate in front of every call to `agent` during a request, as
    `{"reviewers", "timeout_seconds"}`, or None when its calls run unreviewed."""
    if agent == PERSON_AGENT_NAME:
        return None
    return rules.agents.get(agent, {}).get("review")


def model_for(rules, agent):
    """The model `agent`'s LLM calls switch to, when its highest tripped spend rule is
    a `switch_model`; otherwise None."""
    tripped = tripped_rule(rules, agent)
    if tripped is None or tripped["action"]["kind"] != "switch_model":
        return None
    return tripped["action"]["model"]
