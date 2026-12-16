"""
PoultrySense AI - PC Background Service & Auto-Launcher
Listens to mobile app toggle commands via Firebase Realtime Database.
- When 'on': Automatically launches start_ai_server.bat in a visible console window on this PC!
- When 'off': Stops/pauses the AI server on this PC and releases the camera.

This process is meant to run permanently in the background. It is kept alive by
start_watcher_silent.vbs (supervisor) and the PoultrySenseWatcher scheduled task.
All output is also written to poultrysense_watcher.log so failures are visible
even when started with pythonw.exe (which has no console).
"""
import os
import sys
import time
import socket
import subprocess
import threading

try:
    import requests
except Exception:  # pragma: no cover - only happens on a broken install
    requests = None

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
START_BAT = os.path.join(REPO_DIR, "start_ai_server.bat")
STOP_BAT = os.path.join(REPO_DIR, "stop_ai_server.bat")
LOG_PATH = os.path.join(REPO_DIR, "poultrysense_watcher.log")

FIREBASE_URL = os.environ.get(
    "FIREBASE_DATABASE_URL",
    "https://poultrysense-app-default-rtdb.asia-southeast1.firebasedatabase.app",
).rstrip("/")

PORT = int(os.environ.get("POULTRYSENSE_SERVER_PORT", "5000"))
POLL_SEC = max(0.5, float(os.environ.get("POULTRYSENSE_WATCHER_POLL_SEC", "1.5")))
# A freshly launched server loads its model before it starts listening on the
# HTTP port. Never relaunch during this window, otherwise duplicate launches
# would kill or compete with the instance that is still booting.
LAUNCH_GRACE_SEC = max(20.0, float(os.environ.get("POULTRYSENSE_LAUNCH_GRACE_SEC", "90")))

_log_lock = threading.Lock()
_singleton_mutex = None


def log(message):
    """Print and append to a log file. ASCII-only, safe under any Windows code page."""
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with _log_lock:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


def acquire_single_instance():
    """Prevent two watchers from racing to launch the same server."""
    global _singleton_mutex
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "PoultrySenseWatcherSingleton")
        if not handle:
            return True
        # ERROR_ALREADY_EXISTS = 183
        if kernel32.GetLastError() == 183:
            log("Another watcher instance is already running; exiting.")
            return False
        _singleton_mutex = handle
        return True
    except Exception:
        # Never block startup because the mutex API is unavailable.
        return True


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def get_tailscale_ip():
    env_ts = os.environ.get("POULTRYSENSE_TAILSCALE_IP", "").strip()
    if env_ts:
        return env_ts
    try:
        res = subprocess.run(
            ["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=1.5
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                candidate = line.strip()
                parts = candidate.split(".")
                if len(parts) == 4 and int(parts[0]) == 100 and (64 <= int(parts[1]) <= 127):
                    return candidate
    except Exception:
        pass
    return None


def update_cloud_ip_registry(status="idle"):
    if requests is None:
        return
    try:
        local_ip = get_local_ip()
        ts_ip = get_tailscale_ip()
        remote_url = os.environ.get("POULTRYSENSE_REMOTE_URL", "").strip().rstrip("/") or ts_ip
        payload = {
            "ip": local_ip,
            "lan_ip": local_ip,
            "port": PORT,
            "status": status,
            "timestamp": int(time.time() * 1000),
        }
        if ts_ip:
            payload["tailscale_ip"] = ts_ip
        if remote_url:
            payload["remote_url"] = remote_url
        requests.put(
            f"{FIREBASE_URL}/system_control/ai_server_ip.json", json=payload, timeout=3
        )
    except Exception:
        pass


def is_server_listening(port=None, timeout=0.6):
    port = PORT if port is None else port
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def start_ai_server():
    """Launch the AI server in a new console window, or resume it if already up."""
    if is_server_listening(PORT):
        log("AI server is already running on port %d; sending resume signal." % PORT)
        if requests is not None:
            try:
                requests.get(f"http://127.0.0.1:{PORT}/server/resume", timeout=2)
            except Exception:
                pass
        return True

    log("Launching start_ai_server.bat ...")
    try:
        # Launch in a brand-new visible Command Prompt window on the Windows desktop.
        flags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
        subprocess.Popen(
            ["cmd.exe", "/c", START_BAT],
            creationflags=flags,
            cwd=REPO_DIR,
            close_fds=True,
        )
        log("start_ai_server.bat launched.")
        return True
    except Exception as exc:
        log("Error launching start_ai_server.bat: %s" % (exc,))
        return False


def stop_ai_server():
    """Stop the AI server and release the camera."""
    if not is_server_listening(PORT):
        log("AI server is already stopped.")
        return

    log("Stopping AI detection server and releasing camera ...")
    try:
        # 1. Graceful pause/stop HTTP signal
        if requests is not None:
            try:
                requests.get(f"http://127.0.0.1:{PORT}/server/pause", timeout=2)
            except Exception:
                pass

        # 2. Terminate the server process to close the console and free the camera
        subprocess.run(["cmd.exe", "/c", STOP_BAT], cwd=REPO_DIR, timeout=12)
        log("AI server process terminated.")
    except Exception as exc:
        log("Error stopping server: %s" % (exc,))


def main():
    local_ip = get_local_ip()
    log("=" * 65)
    log("  POULTRYSENSE AI - BACKGROUND PC WATCHER & AUTO-LAUNCHER")
    log("  Edge PC LAN IP: %s" % local_ip)
    log("  Watching: %s/system_control/ai_server.json" % FIREBASE_URL)
    log("  Ready to automatically launch start_ai_server.bat from the App!")
    log("=" * 65)

    update_cloud_ip_registry("idle")

    last_state = None
    last_launch_attempt = 0.0
    launch_grace_until = 0.0
    last_ip_sync = time.time()

    while True:
        try:
            now = time.time()

            # Sync IP every 30 seconds so the app can find this PC.
            if now - last_ip_sync > 30.0:
                update_cloud_ip_registry("online" if is_server_listening(PORT) else "idle")
                last_ip_sync = now

            if requests is None:
                time.sleep(POLL_SEC)
                continue

            url = f"{FIREBASE_URL}/system_control/ai_server.json"
            resp = requests.get(url, timeout=3)
            if resp.status_code == 200:
                raw_val = resp.json()
                state = raw_val.strip().lower() if isinstance(raw_val, str) else None

                if state == "on":
                    if is_server_listening(PORT):
                        if last_state and last_state != "on":
                            log("Server is running after an OFF command; sending resume.")
                            try:
                                requests.get(f"http://127.0.0.1:{PORT}/server/resume", timeout=2)
                            except Exception:
                                pass
                    elif now >= launch_grace_until or last_state == "off":
                        # Allow immediate restart when toggling OFF→ON.
                        # Throttle repeated attempts, but retry if a launch failed.
                        if now - last_launch_attempt > 10.0:
                            last_launch_attempt = now
                            if start_ai_server():
                                # Do not relaunch while this instance boots.
                                launch_grace_until = now + LAUNCH_GRACE_SEC
                elif state == "off":
                    if is_server_listening(PORT) and last_state != "off":
                        log("Received 'OFF' command from App! Stopping AI Server...")
                        stop_ai_server()

                if state is not None:
                    last_state = state

        except Exception as exc:
            log("Watcher loop error: %s" % (exc,))

        time.sleep(POLL_SEC)


if __name__ == "__main__":
    if acquire_single_instance():
        try:
            main()
        except KeyboardInterrupt:
            log("Watcher stopped.")
        except Exception as exc:
            log("FATAL watcher error: %s" % (exc,))
            sys.exit(1)
