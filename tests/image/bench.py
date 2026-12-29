"""Two images, timed side by side on every path a caller waits for: ``make speed``.

``bench.py BEFORE AFTER [rounds]``. In each round both images run at once, at the size ECS gives
them, against a fake entitycore that answers after 20 ms. Prints p50 and p99, and exits 1 when a
median got slower for sure: the whole 95% interval of after / before is above ``SLOWER``.
"""

import asyncio
import hashlib
import io
import json
import random
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import median, quantiles
from uuid import UUID, uuid4

import h5py
import numpy as np

LATENCY = 0.02
SLOWER = 1.1
FIXTURES = Path(__file__).parent.parent / "fixtures/data"
MORPHOLOGY, EPHYS = "cell-morphology", "electrical-cell-recording"
ION, SIMULATION = "ion-channel-recording", "single-neuron-simulation"
VOLUMES = ("/tmp", "/var/cache/nginx", "/var/lib/nginx", "/var/run", "/var/cache/fontconfig")

type Samples = dict[str, list[float]]


def big_files() -> dict[str, bytes]:
    """The largest files of each type that are still usual."""
    rng = np.random.default_rng(1)
    steps = rng.normal(size=(50_000, 3)).cumsum(axis=0)
    # sections of 50 points: each starts at the soma or at an earlier point
    parents = np.arange(1, 50_001)
    parents[::50] = rng.integers(1, np.maximum(parents[::50], 2))
    swc = ["1 1 0 0 0 5 -1"]
    for i, parent in enumerate(parents.tolist()):
        x, y, z = steps[i].tolist()
        swc.append(f"{i + 2} 3 {x:.3f} {y:.3f} {z:.3f} 0.5 {parent}")

    def nwb(group: str, data: np.ndarray, **attributes: object) -> bytes:
        buffer = io.BytesIO()
        with h5py.File(buffer, "w") as h5:
            h5.create_dataset(f"{group}/data", data=data, compression="gzip")
            h5[f"{group}/data"].attrs.update(attributes)
            h5.create_dataset(f"{group}/starting_time", data=0.0).attrs["rate"] = 20_000.0
        return buffer.getvalue()

    ephys = rng.normal(size=1_000_000).cumsum() * 1e-5
    ion = rng.normal(size=(100_000, 10)).cumsum(axis=0).astype(np.float32)
    trace = {"x": np.arange(20_000).tolist(), "y": rng.random(20_000).tolist(), "name": "soma"}
    return {
        MORPHOLOGY: "\n".join(swc).encode(),
        EPHYS: nwb("acquisition/ic", ephys, unit="volts", conversion=1.0),
        ION: nwb("acquisition/timeseries/Activation/repetitions/repetition1", ion),
        SIMULATION: json.dumps({"stimulus": [], "simulation": {"soma": [trace] * 10}}).encode(),
    }


SMALL = {
    MORPHOLOGY: (FIXTURES / "morphology.swc").read_bytes(),
    EPHYS: (FIXTURES / "correct_trace.nwb").read_bytes(),
    ION: (FIXTURES / "ion_channel_recording.nwb").read_bytes(),
    SIMULATION: (FIXTURES / "simulation_config.json").read_bytes(),
}


class Bench:
    """One image in its container, with its own fake entitycore."""

    def __init__(self, image: str) -> None:
        self.image, self.container, self.port = image, "", 0
        self.storage_port = 0
        self.files = {"a": SMALL, "b": big_files()}  # by the first letter of the asset id
        self.samples: Samples = defaultdict(list)

    async def entitycore(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Metadata, download redirect and stored file of any asset id: a new id is a new image."""
        try:
            while True:
                request = await reader.readuntil(b"\r\n\r\n")
                await asyncio.sleep(LATENCY)
                # /{route}/{entity}/assets/{asset}[/download]; the file: the same path + /file
                parts = request.split(b" ", 2)[1].decode().strip("/").split("/")
                content, status, location = self.files[parts[3][0]][parts[0]], "200 OK", ""
                if parts[-1] == "download":
                    host = f"host.docker.internal:{self.storage_port}"
                    location = f"Location: http://{host}/{'/'.join(parts[:4])}/file\r\n"
                    status, content = "307 Temporary Redirect", b""
                elif parts[-1] != "file":
                    digest = hashlib.sha256(parts[3].encode()).hexdigest()
                    row = {"id": parts[3], "content_type": "x/y", "size": len(content)}
                    content = json.dumps(row | {"sha256_digest": digest}).encode()
                head = f"HTTP/1.1 {status}\r\n{location}Content-Length: {len(content)}\r\n\r\n"
                writer.write(head.encode() + content)
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            writer.close()

    async def get(self, path: str) -> float:
        """The milliseconds of one request, on its own connection."""
        started = time.perf_counter()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        head = f"GET {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nConnection: close"
        writer.write(f"{head}\r\n\r\n".encode())
        answer = await reader.read()
        writer.close()
        if not answer.startswith(b"HTTP/1.1 200"):
            raise ConnectionError(answer[:300])
        return (time.perf_counter() - started) * 1000

    async def miss(self, route: str, size: str = "a") -> float:
        """A new image; ``size`` "b" is the big file."""
        asset = f"{size}{str(uuid4())[1:]}"
        target = "target=simulation" if route == SIMULATION else "dpi=100"
        query = f"entity_id={uuid4()}&asset_id={asset}&format=webp&{target}"
        return await self.get(f"/core/{route}/preview?{query}")

    async def burst(self) -> None:
        """200 new images at once, and what a caller of a stored one waits meanwhile."""
        routes = (MORPHOLOGY, EPHYS, ION)
        started = time.perf_counter()
        burst = asyncio.gather(*(self.miss(routes[i % 3]) for i in range(200)))
        while not burst.done():
            self.samples["hit during the 200 misses"].append(await self.hit())
            await asyncio.sleep(0.02)
        self.samples["200 misses at once"] += await burst
        self.samples["200 misses at once: all done"].append((time.perf_counter() - started) * 1000)

    async def hit(self) -> float:
        """A stored image."""
        asset = UUID("a" * 32)
        query = f"entity_id={asset}&asset_id={asset}&format=webp&dpi=100"
        return await self.get(f"/core/{MORPHOLOGY}/preview?{query}")

    async def healthy(self) -> None:
        """Wait for the first healthy answer."""
        while True:
            try:
                await asyncio.wait_for(self.get("/health"), 0.5)
            except OSError:  # TimeoutError too
                await asyncio.sleep(0.02)
            else:
                return

    def docker(self, *arguments: str) -> str:
        return subprocess.run(
            ["docker", *arguments], check=True, capture_output=True, text=True
        ).stdout.strip()

    def cgroup(self, file: str) -> str:
        return self.docker("exec", self.container, "cat", f"/sys/fs/cgroup/{file}")

    async def run(self) -> Samples:
        """Every path once, in a new container."""
        server = await asyncio.start_server(self.entitycore, "0.0.0.0", 0)  # noqa: S104 - from the container
        self.storage_port = server.sockets[0].getsockname()[1]
        self.container = self.docker(
            *("run", "-d", "--cpus", "2", "--memory", "4g", "--read-only"),
            *(arg for volume in VOLUMES for arg in ("--tmpfs", f"{volume}:mode=0755")),
            *("--add-host=host.docker.internal:host-gateway", "-p", "127.0.0.1::80"),
            *("-e", f"ENTITY_CORE_URI=http://host.docker.internal:{self.storage_port}"),
            *("-e", f"RENDER_MEMORY_BYTES={2**30}", self.image),
        )
        try:
            started = time.perf_counter()
            self.port = int(self.docker("port", self.container, "80").rsplit(":", 1)[1])
            await self.healthy()
            self.samples["cold start"].append((time.perf_counter() - started) * 1000)
            await self.measure()
        finally:
            self.docker("rm", "-f", self.container)
        return dict(self.samples)

    async def measure(self) -> None:
        samples = self.samples
        await asyncio.sleep(1)
        # One per app process: each has its own Chromium.
        samples["first simulation"] += await asyncio.gather(
            *(self.miss(SIMULATION) for _ in range(2))
        )
        for route in SMALL:
            samples[f"miss {route}"] += [await self.miss(route) for _ in range(20)]
            samples[f"miss big {route}"] += [await self.miss(route, "b") for _ in range(4)]
        await self.hit()
        samples["hit"] += [await self.hit() for _ in range(60)]
        samples["200 hits at once"] += await asyncio.gather(*(self.hit() for _ in range(200)))
        await self.burst()
        samples["memory peak (MB)"].append(int(self.cgroup("memory.peak")) / 2**20)


def measured(image: str) -> Samples:
    return asyncio.run(Bench(image).run())


def interval(before: list[float], after: list[float]) -> tuple[float, float]:
    """95% bootstrap interval of the ratio of the medians, after / before."""
    rng = random.Random(1)  # noqa: S311 - statistics
    ratios = [
        median(rng.choices(after, k=len(after))) / median(rng.choices(before, k=len(before)))
        for _ in range(1000)
    ]
    cuts = quantiles(ratios, n=40)
    return cuts[0], cuts[-1]


def p99(values: list[float]) -> float:
    return sorted(values)[int(0.99 * len(values))]


def main() -> int:
    images, rounds = sys.argv[1:3], int(sys.argv[3]) if len(sys.argv) > 3 else 4
    merged: list[Samples] = [defaultdict(list), defaultdict(list)]
    with ProcessPoolExecutor(2) as pool:  # one event loop each: a client must not slow the other
        for _ in range(rounds):
            for samples, new in zip(merged, pool.map(measured, images), strict=True):
                for name, values in new.items():
                    samples[name] += values
    before, after = merged
    print(f"{'ms (memory: MB)':38} {'p50':>15} {'p99':>15}   after / before, 95% interval")
    slower = False
    for name, old in before.items():
        new = after[name]
        low, high = interval(old, new)
        slower |= low > SLOWER
        verdict = "SLOWER" if low > SLOWER else "better" if high < 1 else "no change for sure"
        print(
            f"{name:38} {median(old):6.0f} → {median(new):6.0f} {p99(old):6.0f} → {p99(new):6.0f}"
            f"   {low:.2f}-{high:.2f}  {verdict}"
        )
    return int(slower)


if __name__ == "__main__":
    sys.exit(main())
