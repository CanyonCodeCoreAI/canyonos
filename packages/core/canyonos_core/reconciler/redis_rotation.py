# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A Redis password rotation on Docker and EC2, as the operator runs one on Kubernetes
(packages/operator/internal/controller/rotation.go): every user of every machine's Redis
gets a new password, and nothing restarts Redis.

`POST /v1/workflow-groups/:id/redis-password/rotate` asks for one: it writes when, as
`requested` in state.REDIS_PASSWORD_ROTATION_KEY. The reconciler owns the rest of that
hash, and takes the rotation a step further on each full pass:

- `answering`: the request the running or last rotation answers. A `requested` that
  differs from it starts a new rotation once none runs.
- `phase`, while one runs: starting, replacing, then finishing.
- `promoted_at`: when the new passwords became current.
- `state` and `message`, which the status reports: rotating; stalled while an agent
  cannot get its replicas back to replace one; failed while a step that failed is tried
  again; rotated once the old passwords no longer work.

The steps:

1. Starting: each user gets a new password, `<user>.next` in the login volume, which
   every machine's Redis takes beside the current one. Then the new one becomes current,
   the old one `<user>.previous`: the Global Controller signs in with the new one from
   its next connection on, and each new container gets it.
2. Replacing: the containers that hold the old one in their env are replaced: every
   machine's metrics collector at once, and each agent's replicas one at a time, each
   drained once its replacement is up, as the reconciler moves replicas onto new code
   (reconciler._remove_unwanted, state.old_redis_passwords_before).
3. Finishing: every Redis takes only the new passwords, and drops the connections opened
   before they became current, and every dashboard connection: the dashboard signs in
   with its old password until Redis first refuses it, then reads its new one from the
   login volume.
"""

import logging
import time

from canyonos_core.controller.controller_context import _is_local_host, list_replicas
from canyonos_core.controller.utils import redis_users
from canyonos_core.controller.utils.container_names import metrics_container_name
from canyonos_core.reconciler import state

logger = logging.getLogger(__name__)

KEY = state.REDIS_PASSWORD_ROTATION_KEY
_STARTING = "starting"
_REPLACING = state.ROTATION_REPLACING
_FINISHING = "finishing"


class RedisPasswordRotation(object):
    """Takes a requested rotation one step further on each full reconcile pass."""

    def __init__(
        self, controller, machine_provisioner, login_dir=redis_users.LOGIN_DIR
    ):
        self.controller = controller
        self.machine_provisioner = machine_provisioner
        self.login_dir = login_dir

    @property
    def redis(self):
        return self.controller.redis

    def advance(self):
        """One step of the rotation asked for, if one runs; a step that fails is tried
        again on the next pass, and its error reported meanwhile."""
        record = self.redis.hgetall(KEY)
        phase = record.get("phase")
        if not phase:
            requested = record.get("requested")
            if not requested or requested == record.get("answering"):
                return
            phase = _STARTING
            self.redis.hset_multiple(
                KEY, {"answering": requested, "phase": phase, "state": "rotating"}
            )
            self.redis.hdel(KEY, "message")
        # A machine that is starting reads the passwords its Redis takes once, and is not
        # up for this rotation to change them until it ends: no step runs meanwhile.
        if self.machine_provisioner.any_starting():
            self._report("rotating", "Waiting for the machines that are starting")
            return
        try:
            # Each step leads to the next in the same pass, unless it has to wait.
            if phase == _STARTING:
                promoted_at = self._start()
                phase = _REPLACING
            else:
                promoted_at = float(record["promoted_at"])
            if phase == _REPLACING:
                waiting, stalled = self._replace(promoted_at)
                if waiting:
                    self._report("stalled" if stalled else "rotating", waiting)
                    return
                self.redis.hset(KEY, "phase", _FINISHING)
                phase = _FINISHING
            if phase == _FINISHING:
                self._finish(promoted_at)
        except Exception as e:
            logger.warning("The Redis password rotation will try again: %s", e)
            self._report("failed", str(e))

    # ------------------------------------------------------------------ #
    #  Steps                                                             #
    # ------------------------------------------------------------------ #

    def _start(self):
        """Step 1; returns when the new passwords became current. Again after a crash
        partway, it neither makes a second new password nor loses the one being
        replaced."""
        for user in redis_users.USERS:
            redis_users.make_next_password(user, self.login_dir)
        self._set_every_redis(redis_users.accepted_passwords(self.login_dir))
        for user in redis_users.USERS:
            redis_users.promote_next_password(user, self.login_dir)
        promoted_at = time.time()
        self._replace_collectors()
        self.redis.hset_multiple(
            KEY, {"phase": _REPLACING, "promoted_at": str(promoted_at)}
        )
        logger.info("New Redis passwords are current; replacing the containers")
        return promoted_at

    def _replace(self, promoted_at):
        """Step 2: ask for the next replacements. Returns what still runs with an old
        password (None once nothing does), and whether an agent cannot get its replicas
        back, which a replacement waits for: its last launch failed."""
        # A machine that came up meanwhile may have started its Redis before step 1.
        self._set_every_redis(redis_users.accepted_passwords(self.login_dir))
        waiting, stalled = [], False
        for agent_name, agent_spec in self.controller.agent_specs_by_name.items():
            replicas = list_replicas(self.redis, agent_name, include_launching=True)
            old = [
                replica
                for replica in replicas
                if float(replica.get("created_at") or 0) < promoted_at
            ]
            if not old:
                continue
            problem = self._replace_next(agent_name, agent_spec, replicas)
            waiting.append(f"{agent_name} ({len(old)}{problem})")
            stalled = stalled or bool(problem)
        # A removed agent's replicas drain on their own; their connections stay until then.
        draining = [
            replica["replica_id"]
            for replica in list_replicas(self.redis)
            if replica["agent_name"] not in self.controller.agent_specs_by_name
            and float(replica.get("created_at") or 0) < promoted_at
        ]
        if draining:
            waiting.append(f"{len(draining)} of removed agents draining")
        if not waiting:
            return None, False
        replacing = "Replacing the replicas started with the old passwords: "
        return replacing + ", ".join(waiting), stalled

    def _replace_next(self, agent_name, agent_spec, replicas):
        """Wake the reconciler, which replaces the agent's replicas started before the new
        passwords one at a time while this step runs. Returns why it cannot, to add to
        the report: "" unless its last launch failed."""
        state.request_reconcile(self.redis, agent_name)
        desired = state.get_desired(self.redis, agent_name, agent_spec["replicas"])
        up = [
            replica
            for replica in replicas
            if "draining_at" not in replica and replica.get("address")
        ]
        launch_error = self.redis.hget(state.LAUNCH_ERRORS_KEY, agent_name)
        if len(up) < desired and launch_error:
            return f"; {len(up)} of {desired} running: {launch_error}"
        return ""

    def _finish(self, promoted_at):
        """Step 3."""
        current = {
            user: [redis_users.current_password(user, self.login_dir)]
            for user in redis_users.USERS
        }
        clients = self._set_every_redis(current)
        # Connections signed in before the new passwords became current.
        max_age = str(max(1, int(time.time() - promoted_at)))
        for client in clients:
            for user in redis_users.USERS:
                client.client.execute_command(
                    "CLIENT", "KILL", "USER", user, "MAXAGE", max_age
                )
            # The dashboard's since then too, signed in with its old password.
            client.client.execute_command(
                "CLIENT", "KILL", "USER", redis_users.DASHBOARD
            )
        for user in redis_users.USERS:
            redis_users.forget_previous_password(user, self.login_dir)
        self._report("rotated", "The old passwords no longer work")
        self.redis.hdel(KEY, "phase", "promoted_at")
        logger.info("Redis password rotation done: the old passwords no longer work")

    # ------------------------------------------------------------------ #
    #  Helpers                                                           #
    # ------------------------------------------------------------------ #

    def _machines(self):
        """Every machine that is up, {host: ssh user}, this one first."""
        machines = {"localhost": None}
        for machine in self.machine_provisioner.machines_for_replicas():
            host = machine["record"].get("private_host")
            if machine["up"] and host and not _is_local_host(host):
                machines[host] = machine["record"].get("user")
        return machines

    def _set_every_redis(self, accepted):
        """Have every machine's Redis take exactly `accepted`, {user: [password, ...]},
        and keep them in its ACL file; returns their clients."""
        clients = [self.controller.machine_redis_at(host) for host in self._machines()]
        for client in clients:
            for user in redis_users.USERS:
                client.client.execute_command(
                    "ACL", "SETUSER", *redis_users.user_rule(user, *accepted[user])
                )
            client.client.execute_command("ACL", "SAVE")
        return clients

    def _replace_collectors(self):
        """Remove every machine's metrics collector, which holds its password in its env,
        and start it again with the current one."""
        for host, user in self._machines().items():
            name = metrics_container_name(host)
            removed = self.controller._run_cmd(["docker", "rm", "-f", name], host, user)
            # Kept, it would hold the old password once that stops working.
            if removed.returncode != 0 and "No such container" not in (
                removed.stderr or ""
            ):
                raise RuntimeError(
                    f"Could not remove the metrics collector {name} on {host}: "
                    f"{(removed.stderr or removed.stdout or '').strip()}"
                )
        self.machine_provisioner.restart_dead_collectors()

    def _report(self, rotation_state, message):
        self.redis.hset_multiple(KEY, {"state": rotation_state, "message": message})
