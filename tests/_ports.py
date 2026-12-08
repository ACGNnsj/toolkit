"""Pick a localhost port the fixtures can bind and Chromium will open."""

import socket

# Chromium refuses to navigate to these ports (net/base/port_util.cc), so a
# fixture that happens to land on one dies with net::ERR_UNSAFE_PORT.
UNSAFE_PORTS = frozenset({
    1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77,
    79, 87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123,
    135, 137, 139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530,
    531, 532, 540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995,
    1719, 1720, 1723, 2049, 3659, 4045, 5060, 5061, 6000, 6566, 6665, 6666,
    6667, 6668, 6669, 6679, 6697, 10080,
})


def free_port(host="127.0.0.1"):
    """Ask the kernel for a port until it hands out one Chromium will open."""
    while True:
        with socket.socket() as sock:
            sock.bind((host, 0))
            port = sock.getsockname()[1]
        if port not in UNSAFE_PORTS:
            return port
