"""Small thread-safe Prometheus text registry without an extra dependency."""

import threading
from collections import defaultdict

HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


class Metrics:
    """Metrics required for service, transfer, lock, and pool observation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._histograms: dict[tuple[str, tuple[tuple[str, str], ...]], list[float | int]] = (
            defaultdict(lambda: [0] * (len(HTTP_BUCKETS) + 2))
        )
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    @staticmethod
    def _labels(labels: dict[str, str]) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(labels.items()))

    def increment(self, name: str, **labels: str) -> None:
        with self._lock:
            self._counters[(name, self._labels(labels))] += 1

    def observe(self, name: str, value: float, **labels: str) -> None:
        observed = max(0.0, value)
        with self._lock:
            histogram = self._histograms[(name, self._labels(labels))]
            for index, bound in enumerate(HTTP_BUCKETS):
                if observed <= bound:
                    histogram[index] += 1
            histogram[-2] += observed
            histogram[-1] += 1

    def gauge(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            self._gauges[(name, self._labels(labels))] = value

    def record_http(self, method: str, route: str, status: int, duration: float) -> None:
        labels = {"method": method, "route": route, "status_code": str(status)}
        self.increment("http_requests_total", **labels)
        self.increment(
            "http_requests_success_total" if status < 400 else "http_requests_failure_total",
            method=method,
            route=route,
        )
        self.observe("http_request_duration_seconds", duration, method=method, route=route)
        if method == "POST" and route == "/transfers":
            self.increment(
                "ledger_transfers_total", result="success" if status < 400 else "failure"
            )

    def update_pool(self, stats: dict[str, int] | None) -> None:
        stats = stats or {}
        size = max(0, stats.get("pool_size", 0))
        available = max(0, stats.get("pool_available", 0))
        self.gauge("ledger_db_pool_connections", max(0, size - available), state="used")
        self.gauge("ledger_db_pool_connections", available, state="idle")
        self.gauge(
            "ledger_db_pool_connections", max(size, stats.get("pool_max", size)), state="max"
        )
        self.gauge("ledger_db_pool_requests_waiting", max(0, stats.get("requests_waiting", 0)))

    @staticmethod
    def _render_labels(
        labels: tuple[tuple[str, str], ...], extra: tuple[str, str] | None = None
    ) -> str:
        values = list(labels) + ([] if extra is None else [extra])
        if not values:
            return ""
        return (
            "{"
            + ",".join(f'{key}="{Metrics._escape_label(value)}"' for key, value in sorted(values))
            + "}"
        )

    @staticmethod
    def _escape_label(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    def render(self) -> str:
        with self._lock:
            counters = dict(self._counters)
            histograms = {key: list(values) for key, values in self._histograms.items()}
            gauges = dict(self._gauges)
        lines: list[str] = []
        types = {
            "http_requests_total": "counter",
            "http_requests_success_total": "counter",
            "http_requests_failure_total": "counter",
            "ledger_transfers_total": "counter",
            "http_request_duration_seconds": "histogram",
            "ledger_db_lock_wait_seconds": "histogram",
            "ledger_db_pool_connections": "gauge",
            "ledger_db_pool_requests_waiting": "gauge",
        }
        names = sorted(
            {name for name, _ in counters}
            | {name for name, _ in histograms}
            | {name for name, _ in gauges}
            | set(types)
        )
        for name in names:
            lines.extend(
                (f"# HELP {name} Application metric {name}.", f"# TYPE {name} {types[name]}")
            )
            for (metric, labels), value in sorted(counters.items()):
                if metric == name:
                    lines.append(f"{name}{self._render_labels(labels)} {value:g}")
            for (metric, labels), value in sorted(gauges.items()):
                if metric == name:
                    lines.append(f"{name}{self._render_labels(labels)} {value:g}")
            for (metric, labels), values in sorted(histograms.items()):
                if metric != name:
                    continue
                for index, bound in enumerate(HTTP_BUCKETS):
                    count = int(values[index])
                    lines.append(
                        f"{name}_bucket{self._render_labels(labels, ('le', str(bound)))} {count}"
                    )
                lines.append(
                    f"{name}_bucket{self._render_labels(labels, ('le', '+Inf'))} {values[-1]}"
                )
                lines.append(f"{name}_sum{self._render_labels(labels)} {values[-2]:g}")
                lines.append(f"{name}_count{self._render_labels(labels)} {values[-1]}")
        return "\n".join(lines) + "\n"


metrics = Metrics()


def observe_lock_wait(lock_type: str, duration: float) -> None:
    metrics.observe("ledger_db_lock_wait_seconds", duration, lock_type=lock_type)
