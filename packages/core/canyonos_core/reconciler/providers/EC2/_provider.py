# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""EC2 backend for the ec2-pool and ec2-assign providers. `providers.bind` sets
`_controller`, which the helpers here use for config and SSH, before any helper runs."""

import functools
import hashlib
import logging
import os
import stat
import subprocess
import threading
import time
import urllib.request
from typing import Any

from canyonos_core.controller.controller_context import DEFAULT_SSH_KEY_PATH
from canyonos_core.controller.utils.docker_utils import docker_available
from canyonos_core.llm_gateway import pricing
from canyonos_shared.ec2 import (
    AGENT_CREATED_BY,
    AGENT_KEY_PAIR_PREFIX,
    ASSIGN_PROVIDER,
    DEFAULT_AMI_ID,
    DEPLOYED_FROM_TAG,
    MACHINE_PLATFORM,
    POOL_PROVIDER,
)

logger = logging.getLogger(__name__)

DEFAULT_SSH_USER = "ubuntu"
# AWS can take minutes to list a machine it just launched.
LAUNCH_LISTING_GRACE_SECONDS = 300
METADATA_URL = "http://169.254.169.254/latest"
METADATA_TIMEOUT_SECONDS = 2
# How long an unreachable metadata service is taken as the answer before asking again.
METADATA_RETRY_SECONDS = 60
# Section keys that default to the deploying machine's own network.
NETWORK_KEYS = ("region", "subnet_id", "security_group_ids")
_controller: Any = None
_own_machine = None
_own_machine_failed_at = None
_own_machine_lock = threading.Lock()
_default_key_lock = threading.Lock()
_key_pair_lock = threading.Lock()
_imported_key_pairs = set()


def _generate_default_key(key_path):
    """Create an ed25519 keypair at the default SSH key path."""
    with _default_key_lock:
        if os.path.isfile(key_path):
            return
        os.makedirs(os.path.dirname(key_path), exist_ok=True, mode=0o700)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path, "-q"],
            check=True,
        )
        os.chmod(key_path, 0o600)


def _ssh_key_path():
    return os.path.expanduser(
        _controller.config.get("ssh_private_key_path") or DEFAULT_SSH_KEY_PATH
    )


def _ensure_ssh_key():
    """Return the path to the SSH private key, creating the default key if it doesn't
    exist yet. Raises if a configured key is missing, unreadable, or open to other users."""
    configured_path = _controller.config.get("ssh_private_key_path")
    key_path = _ssh_key_path()
    if not os.path.isfile(key_path):
        if configured_path:
            raise ValueError(
                f"EC2 SSH private key {configured_path} was not found. CanyonOS deploys "
                "from a container that sees only the workflow group folder, so put the key "
                "there and give ssh_private_key_path relative to it, or leave it "
                "unset to use a generated key."
            )
        _generate_default_key(key_path)
    if not os.access(key_path, os.R_OK):
        raise ValueError(f"EC2 SSH private key is not readable: {key_path}")

    mode = stat.S_IMODE(os.stat(key_path).st_mode)
    if mode & 0o077:
        raise ValueError(
            f"EC2 SSH private key has insecure permissions {mode:04o}: {key_path}. "
            "Use chmod 600 (or 400)."
        )
    return key_path


def preflight():
    """Raise if Docker isn't installed and running on this machine; EC2 replicas run
    images built here."""
    if not docker_available():
        raise RuntimeError(
            "EC2-backed `canyonos deploy` requires local Docker, "
            "but Docker is unavailable or unreachable."
        )


def machine_platform():
    """The Docker platform EC2 machines run: the default AMI is x86."""
    return MACHINE_PLATFORM


def hourly_cost(machine_spec):
    """The USD per hour of one machine of the spec's `machine_type`, or 0 if it has no
    listed price."""
    return pricing.machine_hourly_cost(machine_spec["machine_type"])


def machine_capacity(machine_spec):
    """The vCPUs and memory (MiB) of one machine of the spec's `machine_type`, which
    placement fills with replicas."""
    return _machine_type_capacity(_ec2_config()["region"], machine_spec["machine_type"])


@functools.cache
def _machine_type_capacity(region, machine_type):
    """Ask AWS once per machine type for its vCPUs and memory."""
    import boto3

    described = boto3.client("ec2", region_name=region).describe_instance_types(
        InstanceTypes=[machine_type]
    )["InstanceTypes"][0]
    return {
        "cpu": described["VCpuInfo"]["DefaultVCpus"],
        "memory": described["MemoryInfo"]["SizeInMiB"],
    }


def _read_metadata(path, token):
    request = urllib.request.Request(
        f"{METADATA_URL}/meta-data/{path}",
        headers={"X-aws-ec2-metadata-token": token},
    )
    with urllib.request.urlopen(request, timeout=METADATA_TIMEOUT_SECONDS) as response:
        return response.read().decode().strip()


def _deploying_machine():
    """This machine's EC2 id, region, subnet and security groups from the EC2 metadata
    service, cached; None off EC2 or when unreachable, a failure being cached for
    `METADATA_RETRY_SECONDS`."""
    global _own_machine, _own_machine_failed_at
    with _own_machine_lock:
        recently_failed = (
            _own_machine_failed_at is not None
            and time.monotonic() - _own_machine_failed_at < METADATA_RETRY_SECONDS
        )
        if _own_machine is None and not recently_failed:
            try:
                token_request = urllib.request.Request(
                    f"{METADATA_URL}/api/token",
                    method="PUT",
                    headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
                )
                with urllib.request.urlopen(
                    token_request, timeout=METADATA_TIMEOUT_SECONDS
                ) as response:
                    token = response.read().decode()
                mac = _read_metadata("mac", token)
                interface = f"network/interfaces/macs/{mac}"
                _own_machine = {
                    "machine_id": _read_metadata("instance-id", token),
                    "region": _read_metadata("placement/region", token),
                    "subnet_id": _read_metadata(f"{interface}/subnet-id", token),
                    "security_group_ids": _read_metadata(
                        f"{interface}/security-group-ids", token
                    ).split(),
                }
            except OSError as e:
                _own_machine_failed_at = time.monotonic()
                logger.info("EC2 metadata is unavailable: %s", e)
        return _own_machine


def _section_name():
    """The config section this workflow group's EC2 settings are in: `ec2-assign:` for
    ec2-assign, else `ec2-pool:`."""
    provider = str(_controller.config.get("provider", ""))
    return ASSIGN_PROVIDER if provider.casefold() == ASSIGN_PROVIDER else POOL_PROVIDER


def _ec2_config():
    """Return the config's `ec2-pool:` or `ec2-assign:` section, with `region`, `subnet_id` and
    `security_group_ids` it leaves out taken from the deploying machine's own. Raises
    an error naming the config file if any of them is still unknown."""
    section = _section_name()
    cfg = dict(_controller.config.get(section) or {})
    missing = [key for key in NETWORK_KEYS if not cfg.get(key)]
    if missing:
        own_machine = _deploying_machine()
        if own_machine is None:
            raise RuntimeError(
                f"workflow_group.yaml does not set {section}: "
                f"{', '.join(missing)}, "
                "and this machine's own can't be read from EC2 metadata. Set them, "
                "or deploy from an EC2 machine such as one made by `canyonos provision`."
            )
        for key in missing:
            cfg[key] = own_machine[key]
    return cfg


def _key_pair(key_path):
    """The name of the workflow group's EC2 key pair for an SSH key, which holds a hash
    of the public key, and that public key."""
    public_key = subprocess.run(
        ["ssh-keygen", "-y", "-f", key_path],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.encode()
    workflow_group_id = _controller.config.get("workflow_group_id") or "default"
    fingerprint = hashlib.sha256(public_key).hexdigest()[:8]
    return f"{AGENT_KEY_PAIR_PREFIX}{workflow_group_id}-{fingerprint}", public_key


def _ensure_key_pair_imported(cfg, key_path, client):
    """Import the controller's SSH public key as a per-workflow-group EC2 key pair, if
    it isn't already, tagged with the deploying EC2 machine's id when there is one."""
    from botocore.exceptions import ClientError

    key_name, public_key = _key_pair(key_path)
    request = {"KeyName": key_name, "PublicKeyMaterial": public_key}
    own_machine = _deploying_machine()
    if own_machine:
        request["TagSpecifications"] = [
            {
                "ResourceType": "key-pair",
                "Tags": [
                    {"Key": DEPLOYED_FROM_TAG, "Value": own_machine["machine_id"]}
                ],
            }
        ]

    imported = (cfg["region"], key_name)
    with _key_pair_lock:
        if imported in _imported_key_pairs:
            return key_name
        try:
            _import_key_pair(client, request)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code != "UnauthorizedOperation" or "TagSpecifications" not in request:
                raise
            logger.warning(
                "Importing key pair %s without its %s tag: this machine may not tag "
                "key pairs (ec2:CreateTags on ImportKeyPair), so tearing it down with "
                "`canyonos provision` finds the key pair only while an agent machine "
                "uses it.",
                key_name,
                DEPLOYED_FROM_TAG,
            )
            del request["TagSpecifications"]
            _import_key_pair(client, request)
        _imported_key_pairs.add(imported)
    return key_name


def _import_key_pair(client, request):
    """Import a key pair, taking one already under its name as the same key: the name
    holds a hash of the public key."""
    from botocore.exceptions import ClientError

    try:
        client.import_key_pair(**request)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "InvalidKeyPair.Duplicate":
            raise


def _delete_key_pair(region, client):
    """Delete the workflow group's key pair, once no machine needs it. Optional: one
    that can't be deleted, as without ec2:DeleteKeyPair, is only logged as stale."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        key_name, _ = _key_pair(_ssh_key_path())
    except subprocess.CalledProcessError as exc:
        logger.warning(
            "Not deleting the workflow group's key pair in %s, as its SSH key can't be "
            "read: %s",
            region,
            exc.stderr.strip(),
        )
        return
    try:
        client.delete_key_pair(KeyName=key_name)
    except (BotoCoreError, ClientError) as exc:
        logger.warning(
            "Key pair %s is stale but still in %s. Delete it by hand, or let this "
            "machine delete key pairs (ec2:DeleteKeyPair): %s",
            key_name,
            region,
            exc,
        )
        return
    _imported_key_pairs.discard((region, key_name))
    logger.info("Deleted key pair %s in %s", key_name, region)


def start_machine(machine_spec, launch_id):
    """Launch one machine of the spec's `machine_type`, without waiting for it to boot,
    and return its EC2 id as `machine_id`."""
    import boto3
    from botocore.exceptions import ClientError, NoCredentialsError

    cfg = _ec2_config()
    client = boto3.client("ec2", region_name=cfg["region"])
    key_path = _ensure_ssh_key()
    try:
        key_name = _ensure_key_pair_imported(cfg, key_path, client)
    except NoCredentialsError:
        raise RuntimeError(
            "No AWS credentials found. CanyonOS deploys from a container that can't "
            "read your ~/.aws, so put AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in "
            "the workflow group's .env."
        ) from None
    request = {
        "ImageId": cfg.get("ami_id", DEFAULT_AMI_ID),
        "InstanceType": machine_spec["machine_type"],
        "NetworkInterfaces": [
            {
                "DeviceIndex": 0,
                "SubnetId": cfg["subnet_id"],
                "Groups": cfg["security_group_ids"],
                "AssociatePublicIpAddress": True,
            }
        ],
        "KeyName": key_name,
        # Lets terminate_machine find this machine before its id is saved.
        "ClientToken": launch_id,
        "MinCount": 1,
        "MaxCount": 1,
        "TagSpecifications": [
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "Name", "Value": f"canyonos-{launch_id[:8]}"},
                    {"Key": "CreatedBy", "Value": AGENT_CREATED_BY},
                ],
            },
            {
                "ResourceType": "volume",
                "Tags": [
                    {
                        "Key": "CreatedBy",
                        "Value": AGENT_CREATED_BY,
                    }
                ],
            },
        ],
    }
    own_machine = _deploying_machine()
    if own_machine:
        request["TagSpecifications"][0]["Tags"].append(
            {"Key": DEPLOYED_FROM_TAG, "Value": own_machine["machine_id"]}
        )
    if cfg.get("iam_profile_name"):
        request["IamInstanceProfile"] = {"Name": cfg["iam_profile_name"]}

    market_type = machine_spec.get("market_type", "on-demand")
    # AWS has no "on-demand" MarketType; on-demand is the default.
    if market_type != "on-demand":
        request["InstanceMarketOptions"] = {"MarketType": market_type}

    try:
        response = client.run_instances(**request)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "InvalidKeyPair.NotFound":
            raise
        logger.warning("Key pair %s is gone from AWS; importing it again", key_name)
        _imported_key_pairs.discard((cfg["region"], key_name))
        _ensure_key_pair_imported(cfg, key_path, client)
        response = client.run_instances(**request)
    return {"machine_id": response["Instances"][0]["InstanceId"]}


def wait_for_machine(machine):
    """Wait until the new EC2 machine is running, has a public IP and answers SSH, and
    return its addresses, its SSH user and how long its container gets to start."""
    import boto3
    from botocore.exceptions import WaiterError

    cfg = _ec2_config()
    machine_id = machine["machine_id"]
    client = boto3.client("ec2", region_name=cfg["region"])
    try:
        # Every 2s instead of the default 15s, keeping the default's 10-minute limit.
        client.get_waiter("instance_running").wait(
            InstanceIds=[machine_id], WaiterConfig={"Delay": 2, "MaxAttempts": 300}
        )
    except WaiterError as e:
        reasons = [
            found["StateReason"]["Message"]
            for reservation in (e.last_response or {}).get("Reservations", [])
            for found in reservation["Instances"]
            if "StateReason" in found
        ]
        raise RuntimeError(
            f"EC2 machine {machine_id} never reached running: {'; '.join(reasons) or e}"
        ) from e

    deadline = time.monotonic() + cfg.get("public_ip_timeout", 120)
    described = None
    while time.monotonic() < deadline:
        response = client.describe_instances(InstanceIds=[machine_id])
        for reservation in response.get("Reservations", []):
            for candidate in reservation.get("Instances", []):
                if candidate.get("InstanceId") == machine_id:
                    described = candidate
                    break
            if described:
                break
        if described and described.get("PublicIpAddress"):
            break
        time.sleep(2)

    if not (described and described.get("PublicIpAddress")):
        raise RuntimeError(f"EC2 machine {machine_id} never got a public IP address.")
    # The control plane reaches the machine over the private IP; the public IP is only recorded.
    private_host = described["PrivateIpAddress"]
    user = _controller.config.get(_section_name(), {}).get("ssh_user", DEFAULT_SSH_USER)
    deadline = time.monotonic() + 120
    while True:
        result = _controller._run_cmd(["true"], private_host, user=user)
        if result.returncode == 0:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"SSH never became ready on {user}@{private_host}: "
                f"{(result.stderr or '').strip()}"
            )
        time.sleep(0.5)
    return {
        "private_host": private_host,
        "public_host": described["PublicIpAddress"],
        "user": user,
        "container_timeout": cfg.get("controller_health_timeout", 180),
    }


def machine_alive(machine):
    """Whether the machine still exists: AWS lists it as pending or running. One that
    AWS no longer lists at all is gone too."""
    import boto3
    from botocore.exceptions import ClientError

    client = boto3.client("ec2", region_name=_ec2_config()["region"])
    try:
        response = client.describe_instances(InstanceIds=[machine["machine_id"]])
    except ClientError as e:
        if e.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
            return False
        raise
    return any(
        found["State"]["Name"] in ("pending", "running")
        for reservation in response["Reservations"]
        for found in reservation["Instances"]
    )


def terminate_machine(machine, last=False):
    """Terminate an EC2 machine, found by launch id if its id wasn't saved, and with the
    `last` one delete the key pair they shared. One already gone is not an error; a recent
    launch AWS doesn't list yet raises, so the record is kept and removal is retried."""
    import boto3
    from botocore.exceptions import ClientError

    region = _ec2_config()["region"]
    client = boto3.client("ec2", region_name=region)
    if machine.get("machine_id"):
        machine_ids = [machine["machine_id"]]
    else:
        response = client.describe_instances(
            Filters=[{"Name": "client-token", "Values": [machine["launch_id"]]}]
        )
        machine_ids = [
            found["InstanceId"]
            for reservation in response["Reservations"]
            for found in reservation["Instances"]
        ]
        if (
            not machine_ids
            and time.time() - float(machine["launched_at"])
            < LAUNCH_LISTING_GRACE_SECONDS
        ):
            raise RuntimeError(f"AWS does not list launch {machine['launch_id']} yet")
    if machine_ids:
        try:
            client.terminate_instances(InstanceIds=machine_ids)
        except ClientError as e:
            # AWS stops listing a terminated machine after about an hour.
            if e.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                raise
    if last:
        _delete_key_pair(region, client)
