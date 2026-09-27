"""
discovery.py — IronScout Laptop-Side Auto-Discovery
=====================================================
Listens for rover UDP broadcasts and replies with the laptop's IP so both
sides can discover each other without any hardcoded addresses.

Protocol:
  Rover broadcasts → "IRONSCOUT_ROVER:<pi-ip>:<mjpeg-port>"
  Laptop replies   → "IRONSCOUT_SERVER:<laptop-ip>:<flask-port>"

On receiving a valid broadcast:
  1. Prepends the discovered stream URL to ROVER_STREAM_CANDIDATES so the
     camera reader connects on its next retry cycle.
  2. Replies to the rover's IP on DISCOVERY_PORT — the port the rover's
     listener is bound to, which is not necessarily the source port the
     beacon arrived from.

Runs for the full server lifetime to handle rover restarts and IP changes.
"""

import time
import socket

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Protocol constants — must match rover_config.py
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

DISCOVERY_PORT = 5005
ROVER_BEACON   = 'IRONSCOUT_ROVER'
SERVER_BEACON  = 'IRONSCOUT_SERVER'
FLASK_PORT     = 5000


def get_own_ip(peer='8.8.8.8'):
    """Return the local IP the kernel would use to reach `peer`.

    No packets are sent — connect() on a UDP socket only consults the routing
    table. Returns None when there is no route, so callers can fall back.

    `peer` matters: the default 8.8.8.8 probe resolves the interface holding
    the default route, which fails on an isolated rover hotspot with no
    internet. Passing the rover's own IP instead picks the interface that
    actually reaches the rover, which is the address the rover needs.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((peer, 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def resolve_reply_ip(rover_ip):
    """Best address to advertise to a rover at `rover_ip`.

    Prefers the interface that routes to that rover, then the default-route
    interface. Returns None if neither resolves — better to stay silent than
    to hand the rover a loopback address it can never connect back to.
    """
    ip = get_own_ip(rover_ip) or get_own_ip()
    if ip is None or ip.startswith('127.'):
        return None
    return ip


def discovery_listener_thread(rover_stream_candidates):
    """Listen for rover UDP broadcasts and reply with the laptop's IP.

    Args:
        rover_stream_candidates: the shared list from app.py — discovered
                                 rover stream URLs are prepended here so the
                                 camera reader picks them up on reconnect.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('', DISCOVERY_PORT))
    print(f"[DISCOVERY] Listening for rover broadcasts on UDP port {DISCOVERY_PORT}...")

    last_logged_ip = None

    while True:
        try:
            data, addr = sock.recvfrom(256)
            msg = data.decode('utf-8', errors='ignore').strip()
            if not msg.startswith(ROVER_BEACON + ':'):
                continue

            parts = msg.split(':')
            if len(parts) != 3:
                continue

            rover_ip   = parts[1]
            mjpeg_port = parts[2]
            if not mjpeg_port.isdigit():
                continue
            stream_url = f"http://{rover_ip}:{mjpeg_port}/stream.mjpg"

            # Prepend so the camera reader tries this URL first on reconnect
            if stream_url not in rover_stream_candidates:
                rover_stream_candidates.insert(0, stream_url)
                print(f"[DISCOVERY] Rover found → {stream_url}")

            # Resolve per-beacon: the right source address depends on which
            # interface reaches THIS rover, and that can change under us when
            # the laptop moves between the campus WiFi and the rover hotspot.
            own_ip = resolve_reply_ip(rover_ip)
            if own_ip is None:
                print("[DISCOVERY] No usable local IP toward "
                      f"{rover_ip} — not replying.")
                continue
            if own_ip != last_logged_ip:
                last_logged_ip = own_ip
                print(f"[DISCOVERY] This server is at {own_ip}:{FLASK_PORT}")

            # Reply to the rover's DISCOVERY_PORT, not to addr's ephemeral
            # source port: the rover's listener is bound to DISCOVERY_PORT,
            # and a reply sent anywhere else is silently never read.
            reply = f"{SERVER_BEACON}:{own_ip}:{FLASK_PORT}".encode()
            sock.sendto(reply, (addr[0], DISCOVERY_PORT))

        except OSError as e:
            print(f"[DISCOVERY] Socket error: {e}")
            time.sleep(1.0)
        except Exception as e:
            print(f"[DISCOVERY] Error: {e}")