"""Whether what an app must not reach is really out of its reach, on an install that several people share.

Apps have the internet and nothing else: not this host, not other containers, not the network it is in, not the address where a
cloud keeps its machines' credentials. `ops/firewall.sh` sees to that, and it is easy to leave out. So before a service app starts,
a container is put where the apps are and tries.

From inside, an address that is shut off and one where nobody is look much alike. Two things tell them apart. A packet that is
dropped is answered by nobody, while one that gets through to a host or a router that does not want it is refused, or comes back
as undeliverable: so any answer at all counts as reached. And the firewall refuses one address, at the very end of the rules that
drop the private ones (MARK). Only there is it refused, so being refused there shows that the rules are in force for this network.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import time

from .config import Config
from .docker import Docker, DockerError, Network

log = logging.getLogger("stoa.walls")

MARK = ("192.0.2.87", 87)  # an address reserved for documentation; ops/firewall.sh has it, too
PRIVATE = ("10.255.255.254", "172.31.255.254", "192.168.255.254", "100.127.255.254", "169.254.169.254")
GOOD_FOR, BAD_FOR = 600.0, 15.0  # seconds
RUN_IT = "Run ops/firewall.sh on this host as root: it makes the apps' network, if there is none, and the rules for it."

#: Runs in the container: tries every address at once and says what came of it.
SCRIPT = """
import json, socket, sys, threading
said = {}
def go(host, port):
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect((host, port)); said[f"{host}:{port}"] = "open"
    except (socket.timeout, TimeoutError): said[f"{host}:{port}"] = "silent"
    except ConnectionRefusedError: said[f"{host}:{port}"] = "refused"
    except OSError as e: said[f"{host}:{port}"] = "answered " + str(e.errno)
threads = [threading.Thread(target=go, args=tuple(t)) for t in json.loads(sys.argv[1])]
[t.start() for t in threads]; [t.join() for t in threads]
print(json.dumps(said))
"""


class Walls:
    def __init__(self, config: Config, docker: Docker) -> None:
        self._config = config
        self._docker = docker
        self._lock = asyncio.Lock()
        self._found: tuple[float, str, Network | None, bool] | None = None

    @property
    def problem(self) -> str:
        """Why service apps are not started, as far as is known now. "" also before anybody has looked."""
        return self._found[1] if self._found else ""

    @property
    def open(self) -> bool:
        """Whether something was reached that must not be, and not merely that this could not be tried."""
        return bool(self._found and self._found[3])

    async def check(self, runtime: str | None, patience: float = BAD_FOR) -> tuple[str, Network | None]:
        """(what is wrong, or "", and the apps' network). What was found is used for a while."""
        async with self._lock:
            if self._found is None or time.monotonic() - self._found[0] > (patience if self._found[1] else GOOD_FOR):
                before = self.problem
                problem, network, reached = await self._look(runtime)
                self._found = (time.monotonic(), problem, network, reached)
                if problem != before:
                    log.warning("service apps are not started: %s", problem) if problem else log.info("the apps' network is shut off as it should be")
            return self._found[1], self._found[2]

    async def _look(self, runtime: str | None) -> tuple[str, Network | None, bool]:
        name = self._config.network
        try:
            network = await self._docker.network(name)
        except DockerError as exc:
            return f"The network of the apps could not be looked at: {exc}", None, False
        if network is None:
            return f"There is no network {name!r} for the apps yet. {RUN_IT}", None, False
        if not network.apart:
            return f"The network {name!r} lets its containers reach each other, so apps of different people could. Remove it (docker network rm {name}). {RUN_IT}", network, True
        if network.ipv6 or not network.subnet or not network.gateway:
            return f"The network {name!r} is not one that ops/firewall.sh makes, which has an IPv4 range of its own and no IPv6. Remove it (docker network rm {name}). {RUN_IT}", network, False
        targets = [MARK, *((host, 9) for host in PRIVATE), ("169.254.169.254", 80)]
        for host in sorted({network.gateway, *await asyncio.to_thread(own_addresses)}):  # which may ask a name server
            targets += [(host, port) for port in (9, 22, self._config.port)]
        try:
            said = json.loads(await self._docker.try_out(name, network.last(1), runtime, self._config.image, SCRIPT, json.dumps(targets)))
            tried = {f"{host}:{port}": str(said[f"{host}:{port}"]) for host, port in targets}
        except (DockerError, ValueError, KeyError, TypeError) as exc:
            return f"It could not be tried out what apps can reach, so none is started: {exc}", network, False
        mark = tried.pop(f"{MARK[0]}:{MARK[1]}")
        reached = sorted(where for where, how in tried.items() if how != "silent")
        if reached:
            return f"A container on the apps' network got an answer from {', '.join(reached[:4])}, which has to be out of reach for apps. {RUN_IT}", network, True
        if mark != "refused" or await _refused_here():
            return f"The rules that keep apps away from this host and the private networks are not in force. {RUN_IT}", network, True
        return "", network, False


async def _refused_here() -> bool:
    """If this host is refused at MARK as well, it is not the firewall for the apps that does it."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(*MARK), 2)
        writer.close()
    except ConnectionRefusedError:
        return True
    except (OSError, asyncio.TimeoutError):
        return False
    return True


def own_addresses() -> set[str]:
    """Addresses of this host in the networks it is in, without the loopback."""
    found = set()
    with contextlib.suppress(OSError):
        found |= {str(a[4][0]) for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # sends nothing: it only makes the system choose the address it would send from
        found.add(s.getsockname()[0])
    return {a for a in found if not a.startswith("127.")}
