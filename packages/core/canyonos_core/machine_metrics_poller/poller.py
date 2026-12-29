# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Samples this machine's resource usage every interval into its Redis metrics hash
(``machine:{host}:metrics``) for the GlobalController. A failed poll is logged and
skipped; the process is not restarted if it dies."""

from __future__ import annotations

import logging
import os
import signal
import time

try:
    from canyonos_core.controller.utils.redis_client import RedisClient
    from canyonos_core.controller.utils.gpu_metrics import read_gpu_metrics
except ImportError:
    from redis_client import RedisClient
    from gpu_metrics import read_gpu_metrics

import psutil

from canyonos_shared.redis_keys import machine_metrics_key
from canyonos_shared.redis_address import default_redis_host, default_redis_port

logger = logging.getLogger("machine_metrics")

DEFAULT_POLL_INTERVAL = 1.0
# Sleep in small slices between polls so SIGTERM stays responsive.
_SLEEP_SLICE_SECONDS = 0.5

# The collector container mounts the host root at /host so disk usage reads the machine.
HOST_ROOT = "/host" if os.path.isdir("/host") else "/"


class MachineMetricsPoller:
    def __init__(self, redis_client, metrics_key, interval=DEFAULT_POLL_INTERVAL):
        self.redis = redis_client
        self.metrics_key = metrics_key
        self.interval = interval
        self._running = True
        self._prev_disk_io = None
        self._prev_net_io = None
        # psutil measures CPU between calls; primed so the first reading isn't 0.0.
        psutil.cpu_percent(interval=None)

    def _collect(self):
        """Snapshot this machine's metrics and total capacity."""
        sample = {"observed_at": str(time.time())}
        for section in (
            self._cpu,
            self._memory,
            self._gpu,
            self._disk,
            self._network,
            self._capacity,
        ):
            try:
                sample.update(section())
            except Exception as e:  # noqa: BLE001
                logger.warning("metrics section %s failed: %s", section.__name__, e)
        return sample

    def _cpu(self):
        utilization = psutil.cpu_percent(interval=None)
        return {
            "canyonos.machine.cpu.utilization": str(utilization),
            "canyonos.machine.cpu.available": str(max(100.0 - utilization, 0.0)),
            "canyonos.machine.cpu.pressure": str(self._pressure("cpu")),
        }

    def _memory(self):
        vm = psutil.virtual_memory()
        return {
            "canyonos.machine.memory.utilization": str(vm.percent),
            "canyonos.machine.memory.used": str(vm.used),
            "canyonos.machine.memory.available": str(vm.available),
            "canyonos.machine.memory.pressure": str(self._pressure("memory")),
        }

    def _gpu(self):
        utilization, mem_used, mem_free = read_gpu_metrics()
        return {
            "canyonos.machine.gpu.utilization": str(utilization),
            "canyonos.machine.gpu.memory.used": str(mem_used),
            "canyonos.machine.gpu.memory.available": str(mem_free),
        }

    def _disk(self):
        """Return the host's disk metrics, ready to store in Redis."""
        usage = psutil.disk_usage(HOST_ROOT)
        fields = {
            "canyonos.machine.disk.utilization": str(usage.percent),
            "canyonos.machine.disk.free": str(usage.free),
            "canyonos.machine.uptime": str(max(time.time() - psutil.boot_time(), 0.0)),
        }
        io = psutil.disk_io_counters()
        read_bps, write_bps = self._io_rate(
            "_prev_disk_io",
            io,
            ("read_bytes", "write_bytes") if io else None,
        )
        fields["canyonos.machine.disk.read"] = str(read_bps)
        fields["canyonos.machine.disk.write"] = str(write_bps)
        return fields

    def _network(self):
        io = psutil.net_io_counters()
        rx_bps, tx_bps = self._io_rate(
            "_prev_net_io",
            io,
            ("bytes_recv", "bytes_sent") if io else None,
        )
        return {
            "canyonos.machine.network.rx": str(rx_bps),
            "canyonos.machine.network.tx": str(tx_bps),
        }

    def _capacity(self):
        """Total physical capacity of this machine."""
        return {
            "canyonos.machine.cpu.count": str(psutil.cpu_count()),
            "canyonos.machine.memory.total": str(psutil.virtual_memory().total),
            "canyonos.machine.disk.total": str(psutil.disk_usage(HOST_ROOT).total),
        }

    def _pressure(self, resource):
        """Linux PSI 'some' avg10 for cpu/memory, as a percent. Falls back to a
        load-average proxy for cpu, or 0.0 when PSI is unavailable (e.g. macOS)."""
        try:
            with open(f"/proc/pressure/{resource}") as fh:
                for line in fh:
                    if line.startswith("some"):
                        for token in line.split():
                            if token.startswith("avg10="):
                                return float(token.split("=", 1)[1])
        except (OSError, ValueError):
            pass
        if resource == "cpu":
            try:
                cores = psutil.cpu_count() or 1
                return round(os.getloadavg()[0] / cores * 100.0, 2)
            except (OSError, AttributeError):
                pass
        return 0.0

    def _io_rate(self, prev_attr, counters, field_names):
        """(a, b) bytes/sec of two cumulative counters since the last poll."""
        now = time.time()
        if counters is None or field_names is None:
            return 0.0, 0.0
        a_field, b_field = field_names
        current = (getattr(counters, a_field), getattr(counters, b_field))
        prev = getattr(self, prev_attr)
        setattr(self, prev_attr, (current, now))
        if prev is None:
            return 0.0, 0.0
        prev_values, prev_time = prev
        elapsed = now - prev_time
        if elapsed <= 0:
            return 0.0, 0.0
        return (
            max(current[0] - prev_values[0], 0) / elapsed,
            max(current[1] - prev_values[1], 0) / elapsed,
        )

    def _write_once(self):
        self.redis.hset_multiple(self.metrics_key, self._collect())

    def stop(self, *_):
        """Signal the run loop to exit (SIGTERM/SIGINT handler)."""
        self._running = False

    def run(self):
        """Write this machine's metrics to Redis every interval until stopped."""
        logger.info(
            "Machine metrics poller started (key=%s, interval=%.1fs).",
            self.metrics_key,
            self.interval,
        )
        while self._running:
            try:
                self._write_once()
            except Exception as e:  # noqa: BLE001
                logger.warning("Machine metrics poll failed (non-fatal): %s", e)
            slept = 0.0
            while self._running and slept < self.interval:
                time.sleep(min(_SLEEP_SLICE_SECONDS, self.interval - slept))
                slept += _SLEEP_SLICE_SECONDS
        logger.info("Machine metrics poller exiting.")


def _metrics_key_from_env():
    """Prefer the key GlobalController hands us; otherwise compose a machine-scoped one.
    This process is one-per-machine, so the key is keyed by host, not by replica."""
    metrics_key = os.environ.get("CANYONOS_METRICS_KEY")
    if metrics_key:
        return metrics_key
    host = os.environ.get("CANYONOS_AGENT_HOST", "localhost")
    return machine_metrics_key(host)


def main():
    """Start recording this machine's resource usage to Redis every few seconds until
    stopped. The Global Controller runs one on each host."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    interval = float(os.environ.get("CANYONOS_POLL_INTERVAL", DEFAULT_POLL_INTERVAL))

    poller = MachineMetricsPoller(
        RedisClient(host=default_redis_host(), port=default_redis_port()),
        _metrics_key_from_env(),
        interval,
    )
    signal.signal(signal.SIGTERM, poller.stop)
    signal.signal(signal.SIGINT, poller.stop)
    poller.run()


if __name__ == "__main__":
    main()
