"""
discovery.py — IronScout Laptop-Side Auto-Discovery
=====================================================
Listens for rover UDP broadcasts and replies with the laptop's IP so both
sides can discover each other without any hardcoded addresses.

Protocol (signed with the shared rover token — see app.py's ROVER_AUTH_TOKEN):
  Rover broadcasts → "IRONSCOUT_ROVER:<pi-ip>:<mjpeg-port>:<nonce>:<rover-sig>"
  Laptop replies   → "IRONSCOUT_SERVER:<laptop-ip>:<flask-port>:<server-sig>"

  rover-sig  = HMAC-SHA256(token, "ROVER|<pi-ip>|<mjpeg-port>|<nonce>")
  server-sig = HMAC-SHA256(token, "SERVER|<laptop-ip>|<flask-port>|<nonce>")

Why signed: unsigned beacons let anyone on the WiFi broadcast "I am the
server" — the rover then switched to that address, sent it the rover token
and, on its next connect, took driving commands from it. The reply signs the
rover's fresh random nonce (a challenge), so a recorded genuine reply can't
be replayed later. A timestamp couldn't do that job: the Pi has no
battery-backed clock, so its time is wrong whenever it boots offline. The
"ROVER|"/"SERVER|" prefixes stop one side's signature being passed off as
the other's.

On receiving a valid (correctly signed) broadcast:
  1. Prepends the discovered stream URL to ROVER_STREAM_CANDIDATES so the
     camera reader connects on its next retry cycle.
  2. Replies to the rover's IP on DISCOVERY_PORT — the port the rover's
     listener is bound to, which is not necessarily the source port the
     beacon arrived from.

Runs for the full server lifetime to handle rover restarts and IP changes.
"""

import hashlib
import hmac
import time
import socket

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Protocol constants — must match rover_config.py
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

DISCOVERY_PORT = 5005
ROVER_BEACON   = 'IRONSCOUT_ROVER'
SERVER_BEACON  = 'IRONSCOUT_SERVER'
FLASK_PORT     = 5000


def beacon_signature(token, role, ip, port, nonce):
    """HMAC over one beacon's fields. Must match rover_network.py exactly."""
    msg = f"{role}|{ip}|{port}|{nonce}".encode()
    return hmac.new(token.encode(), msg, hashlib.sha256).hexdigest()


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


def discovery_listener_thread(rover_stream_candidates, rover_token):
    """Listen for rover UDP broadcasts and reply with the laptop's IP.

    Args:
        rover_stream_candidates: the shared list from app.py — discovered
                                 rover stream URLs are prepended here so the
                                 camera reader picks them up on reconnect.
        rover_token:             the shared secret both beacons are signed
                                 with (app.py's ROVER_AUTH_TOKEN).
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('', DISCOVERY_PORT))
    print(f"[DISCOVERY] Listening for rover broadcasts on UDP port {DISCOVERY_PORT}...")

    last_logged_ip = None
    warned = set()   # sources already told about a bad beacon — warn once each

    while True:
        try:
            data, addr = sock.recvfrom(256)
            msg = data.decode('utf-8', errors='ignore').strip()
            if not msg.startswith(ROVER_BEACON + ':'):
                continue

            parts = msg.split(':')
            if len(parts) != 5:
                # 3 parts = a rover still running the old, unsigned code.
                if addr[0] not in warned:
                    warned.add(addr[0])
                    print(f"[DISCOVERY] Ignoring unsigned rover beacon from {addr[0]}. "
                          f"Copy the updated IronScout/rover/ folder (incl. .rover_token) to the Pi.")
                continue

            _, rover_ip, mjpeg_port, nonce, sig = parts
            if not mjpeg_port.isdigit() or not nonce:
                continue
            expected = beacon_signature(rover_token, 'ROVER', rover_ip, mjpeg_port, nonce)
            if not hmac.compare_digest(sig.encode(), expected.encode()):
                # Wrong token on the Pi, or a forged beacon. Either way it
                # must not add a camera URL or learn this server's address.
                if addr[0] not in warned:
                    warned.add(addr[0])
                    print(f"[DISCOVERY] Ignoring rover beacon with a bad signature from "
                          f"{addr[0]} (wrong .rover_token on the Pi, or not our rover).")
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
            reply_sig = beacon_signature(rover_token, 'SERVER', own_ip, FLASK_PORT, nonce)
            reply = f"{SERVER_BEACON}:{own_ip}:{FLASK_PORT}:{reply_sig}".encode()
            sock.sendto(reply, (addr[0], DISCOVERY_PORT))

        except OSError as e:
            print(f"[DISCOVERY] Socket error: {e}")
            time.sleep(1.0)
        except Exception as e:
            print(f"[DISCOVERY] Error: {e}")