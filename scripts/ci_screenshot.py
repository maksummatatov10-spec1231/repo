#!/usr/bin/env python3
"""
CI screenshot harness for BBS 2 (Minecraft 26.3).

Installs Fabric + BBS into a scratch Minecraft directory, boots a vanilla
dedicated server to generate a world, joins it from the client under Xvfb
(software GL / llvmpipe) and captures PNG screenshots of the running game.

Exit code 0 only if an in-world screenshot was taken while the client was
still alive; screenshots and logs are always left in --output.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import requests

MC_VERSION = "26.3"
LOADER_VERSION = "0.19.5"
FABRIC_VERSION_ID = f"fabric-loader-{LOADER_VERSION}-{MC_VERSION}"

FABRIC_API_URL = (
    "https://maven.fabricmc.net/net/fabricmc/fabric-api/fabric-api/"
    "0.161.0+26.3/fabric-api-0.161.0+26.3.jar"
)
IRIS_URL = (
    "https://api.modrinth.com/maven/maven/modrinth/iris/"
    "1.12.3+26.3-fabric/iris-1.12.3+26.3-fabric.jar"
)
SODIUM_URL = (
    "https://api.modrinth.com/maven/maven/modrinth/sodium/"
    "mc26.3-0.9.4-fabric/sodium-mc26.3-0.9.4-fabric.jar"
)
VERSION_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"

DISPLAY_NUM = ":99"
SCREEN = "1280x720x24"
SERVER_PORT = 25565

WINDOW_TIMEOUT = 240
GATE_TIMEOUT = 300
LOGIN_TIMEOUT = 600
SERVER_READY_TIMEOUT = 300
PROGRESS_EVERY = 15


DEBUG_LOG: Path | None = None
CHECKS: list = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok)))
    log(f"CHECK [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))


def md5_file(path: Path) -> str:
    import hashlib

    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def mean_luma(path: Path) -> float:
    """Mean luminance of a downscaled copy; world shots are ~148, the
    dashboard overlay ~11-33, so 80 cleanly separates the two states."""
    from PIL import Image

    im = Image.open(path).convert("L").resize((64, 36))
    data = im.tobytes()
    return sum(data) / len(data)


def log(msg: str) -> None:
    print(msg, flush=True)
    if DEBUG_LOG is not None:
        try:
            with open(DEBUG_LOG, "a") as f:
                f.write(msg + "\n")
        except OSError:
            pass


def download(url: str, dest: Path, retries: int = 3) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            log(f"downloading {url} -> {dest} (attempt {attempt})")
            resp = requests.get(url, timeout=120, stream=True)
            resp.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    f.write(chunk)
            log(f"  done ({dest.stat().st_size} bytes)")
            return
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"  failed: {e}")
            time.sleep(3 * attempt)
    raise RuntimeError(f"download failed: {url}: {last}")


def read_if_exists(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def file_contains(path: Path, needle: str) -> bool:
    return needle in read_if_exists(path)


def wait_for(desc: str, timeout: float, probe, abort=None, interval: float = 2.0):
    """Poll probe() until truthy. abort() returns an error string to fail fast."""
    deadline = time.time() + timeout
    next_progress = time.time() + PROGRESS_EVERY
    while True:
        if abort is not None:
            err = abort()
            if err:
                raise RuntimeError(err)
        result = probe()
        if result:
            log(f"OK: {desc}")
            return result
        now = time.time()
        if now >= deadline:
            raise TimeoutError(f"timed out after {int(timeout)}s waiting for: {desc}")
        if now >= next_progress:
            log(f"  still waiting for {desc} ({int(deadline - now)}s left)...")
            next_progress = now + PROGRESS_EVERY
        time.sleep(interval)


def xdo(env, *args):
    return subprocess.run(
        ["xdotool", *args], env=env, capture_output=True, text=True
    )


def find_window(env: dict, client_pid: int, out: Path) -> str | None:
    strategies = [
        ("pid", ["search", "--pid", str(client_pid)]),
        ("class", ["search", "--class", "(?i)minecraft"]),
        ("name", ["search", "--name", "(?i)minecraft"]),
    ]
    for label, args in strategies:
        proc = xdo(env, *args)
        ids = proc.stdout.split()
        if ids:
            log(f"window found via {label}: {ids[0]}")
            return ids[0]
    if not getattr(find_window, "_dumped", False):
        find_window._dumped = True
        allp = xdo(env, "search", "--name", ".*")
        ids = allp.stdout.split()
        desc = []
        for wid in ids[:20]:
            nm = xdo(env, "getwindowname", wid).stdout.strip()
            cls = xdo(env, "getwindowclassname", wid).stdout.strip()
            desc.append(f"{wid} name={nm!r} class={cls!r}")
        log(f"all X windows ({len(ids)}): {desc}")
        xi = shutil.which("xwininfo")
        if xi:
            t = subprocess.run(
                [xi, "-root", "-tree"], env=env, capture_output=True, text=True
            )
            (out / "windows.txt").write_text(t.stdout + "\n" + t.stderr)
    return None


def focus_window(env, wid) -> None:
    xdo(env, "windowfocus", "--sync", wid)


def press(env, keysym: str) -> None:
    log(f"key press: {keysym}")
    xdo(env, "key", "--clearmodifiers", keysym)


def shot(env, out: Path, name: str):
    path = out / f"{name}.png"
    proc = subprocess.run(
        ["import", "-display", DISPLAY_NUM, "-window", "root", str(path)],
        env=env,
        capture_output=True,
        text=True,
    )
    ok = proc.returncode == 0 and path.exists()
    log(f"shot {name}: {'ok' if ok else 'FAILED ' + proc.stderr.strip()}")
    return path if ok else None


def stop_process(proc, name: str, timeout: int = 15) -> None:
    if proc is None or proc.poll() is not None:
        return
    log(f"stopping {name} (pid {proc.pid})")
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log(f"  {name} did not die")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--minecraft-dir", required=True)
    ap.add_argument("--server-dir", required=True)
    ap.add_argument("--bbs-jar", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()

    md = Path(args.minecraft_dir).resolve()
    server_dir = Path(args.server_dir).resolve()
    bbs_jar = Path(args.bbs_jar).resolve()
    out = Path(args.output).resolve()
    out.mkdir(parents=True, exist_ok=True)

    global DEBUG_LOG
    DEBUG_LOG = out / "debug.log"
    CHECKS.clear()
    log(f"== ci_screenshot start {time.strftime('%Y-%m-%d %H:%M:%S')} ==")
    log(f"args: md={md} server={server_dir} jar={bbs_jar} out={out}")
    log(f"python={sys.version.split()[0]} java={shutil.which('java')}")

    java = shutil.which("java")
    if not java:
        log("FATAL: java not found on PATH")
        return 1
    if not bbs_jar.is_file():
        log(f"FATAL: BBS jar not found: {bbs_jar}")
        return 1

    md.mkdir(parents=True, exist_ok=True)
    server_dir.mkdir(parents=True, exist_ok=True)

    import minecraft_launcher_lib.command as mll_command
    import minecraft_launcher_lib.fabric as mll_fabric

    client_proc = None
    server_proc = None
    xvfb_proc = None
    server_log_path = server_dir / "server.log"
    server_log_f = None
    exit_code = 1

    try:
        # --- 1. Fabric client install (installs vanilla + assets + natives too) ---
        log("== installing Minecraft + Fabric ==")
        mll_fabric.install_fabric(
            MC_VERSION, str(md), loader_version=LOADER_VERSION, java=java
        )
        version_dir = md / "versions" / FABRIC_VERSION_ID
        if not version_dir.is_dir():
            raise RuntimeError(f"fabric version dir missing: {version_dir}")
        log(f"fabric version ready: {FABRIC_VERSION_ID}")

        # --- 2. mods ---
        log("== installing mods ==")
        mods_dir = md / "mods"
        mods_dir.mkdir(exist_ok=True)
        for name, url in (
            ("fabric-api.jar", FABRIC_API_URL),
            ("iris.jar", IRIS_URL),
            ("sodium.jar", SODIUM_URL),
        ):
            download(url, mods_dir / name)
        shutil.copyfile(bbs_jar, mods_dir / "bbs.jar")
        log("mods: " + ", ".join(sorted(p.name for p in mods_dir.glob("*.jar"))))

        # --- 3. dedicated server: generate world, keep it running for the client ---
        log("== starting dedicated server ==")
        manifest = requests.get(VERSION_MANIFEST_URL, timeout=60).json()
        vinfo = next(v for v in manifest["versions"] if v["id"] == MC_VERSION)
        vjson = requests.get(vinfo["url"], timeout=60).json()
        server_jar = server_dir / "server.jar"
        download(vjson["downloads"]["server"]["url"], server_jar)

        (server_dir / "eula.txt").write_text("eula=true\n")
        (server_dir / "server.properties").write_text(
            "online-mode=false\n"
            "white-list=false\n"
            "enforce-secure-profile=false\n"
            "view-distance=4\n"
            "simulation-distance=4\n"
            "spawn-protection=0\n"
            "gamemode=creative\n"
            "difficulty=peaceful\n"
            "max-players=1\n"
            "motd=BBS CI\n"
        )
        server_log_f = open(server_log_path, "w")
        server_proc = subprocess.Popen(
            [java, "-Xmx1G", "-jar", "server.jar", "nogui"],
            cwd=str(server_dir),
            stdin=subprocess.PIPE,
            stdout=server_log_f,
            stderr=subprocess.STDOUT,
            text=True,
        )

        wait_for(
            f"server world ready ('Done (' in {server_log_path})",
            SERVER_READY_TIMEOUT,
            lambda: file_contains(server_log_path, "Done ("),
            abort=lambda: (
                f"server exited early with code {server_proc.poll()}"
                if server_proc.poll() is not None
                else None
            ),
        )

        # --- 4. Xvfb + software GL ---
        log("== starting Xvfb ==")
        xvfb_proc = subprocess.Popen(
            ["Xvfb", DISPLAY_NUM, "-screen", "0", SCREEN, "-nolisten", "tcp"]
        )
        time.sleep(1.5)
        env = dict(os.environ, DISPLAY=DISPLAY_NUM, LIBGL_ALWAYS_SOFTWARE="1")

        glxinfo = shutil.which("glxinfo")
        if glxinfo:
            g = subprocess.run([glxinfo, "-B"], env=env, capture_output=True, text=True)
            (out / "glx.txt").write_text(g.stdout + g.stderr)
            log("glxinfo written")

        vulkaninfo = shutil.which("vulkaninfo")
        if vulkaninfo:
            v = subprocess.run(
                [vulkaninfo, "--summary"], env=env, capture_output=True, text=True
            )
            (out / "vulkaninfo.txt").write_text(v.stdout + v.stderr)
            log("vulkaninfo written")

        if shutil.which("pulseaudio"):
            subprocess.Popen(
                [
                    "pulseaudio",
                    "--start",
                    "--exit-idle-time=-1",
                    "--log-level=error",
                ],
                env=env,
            )
            time.sleep(1)

        # --- 5. launch client (auto-joins the local server) ---
        log("== launching client ==")
        logs_dir = md / "logs"
        if logs_dir.exists():
            shutil.rmtree(logs_dir)

        # The first-run onboarding welcome screen blocks --quickPlayMultiplayer;
        # the remaining keys keep the client quiet and windowed under Xvfb with a
        # small render distance so terrain loads fast on lavapipe.
        options_txt = md / "options.txt"
        if not options_txt.exists():
            forced = [
                "onboardAccessibility:false",
                "soundCategory_master:0.0",
                "pauseOnLostFocus:false",
                "skipMultiplayerWarning:true",
                "joinedFirstServer:true",
                "fullscreen:false",
                "tutorialStep:none",
                "renderDistance:4",
            ]
            options_txt.write_text("\n".join(forced) + "\n")
            log(f"seeded {options_txt}")

        options = {
            "username": "BBSPlayer",
            "uuid": str(uuid.uuid4()),
            "token": "",
            "executablePath": java,
            "gameDirectory": str(md),
            "jvmArguments": ["-Xmx2G"],
            "customResolution": True,
            "resolutionWidth": "1280",
            "resolutionHeight": "720",
            # MC 26.3 removed --server/--port; quick play joins on startup.
            # quickPlayPath must be set as well, otherwise mll's client.json
            # feature gate (has_quick_plays_support) strips quick play args.
            "quickPlayPath": "quickPlay/log.json",
            "quickPlayMultiplayer": f"127.0.0.1:{SERVER_PORT}",
            "enableLoggingConfig": True,
            "launcherName": "bbs-ci",
            "launcherVersion": "1.0",
        }
        cmd = mll_command.get_minecraft_command(FABRIC_VERSION_ID, str(md), options)
        log("launch: " + " ".join(cmd))
        client_stdout = open(out / "client-stdout.log", "w")
        client_proc = subprocess.Popen(
            cmd,
            cwd=str(md),
            env=env,
            stdout=client_stdout,
            stderr=subprocess.STDOUT,
        )

        latest_log = md / "logs" / "latest.log"
        stdout_log = out / "client-stdout.log"

        def client_dead():
            if client_proc.poll() is not None:
                tail = read_if_exists(stdout_log)[-4000:]
                return (
                    f"client exited early with code {client_proc.poll()}; "
                    f"stdout tail:\n{tail}"
                )
            return None

        # --- 6. wait for window ---
        wid = wait_for(
            "Minecraft window",
            WINDOW_TIMEOUT,
            lambda: find_window(env, client_proc.pid, out),
            abort=client_dead,
        )
        focus_window(env, wid)
        time.sleep(1)
        shot(env, out, "00-window")

        # --- 7. BBS backend gate marker (best effort) + boot shot ---
        gate_probe = lambda: (  # noqa: E731
            file_contains(latest_log, "BBS 2: graphics backend is")
            or file_contains(stdout_log, "BBS 2: graphics backend is")
        )
        gate_seen = True
        try:
            wait_for("BBS backend gate log", GATE_TIMEOUT, gate_probe, abort=client_dead)
        except TimeoutError as e:
            gate_seen = False
            log(f"WARN: gate marker not seen ({e}) - continuing")
        check("gate marker: graphics backend logged", gate_seen)

        # --- 8. wait for world join, settle, capture world ---
        wait_for(
            "server reports player login",
            LOGIN_TIMEOUT,
            lambda: file_contains(server_log_path, "logged in with entity"),
            abort=client_dead,
        )
        shot(env, out, "01-boot")
        check(
            "boot shot captured (loading screen)",
            (out / "01-boot.png").exists() and (out / "01-boot.png").stat().st_size > 5000,
        )
        log("settling 45s for terrain render on llvmpipe...")
        time.sleep(45)
        wid = find_window(env, client_proc.pid, out) or wid
        focus_window(env, wid)
        time.sleep(0.5)
        shot(env, out, "02-world")
        luma02 = mean_luma(out / "02-world.png")
        check("world shot rendered (bright frame)", luma02 > 80, f"luma={luma02:.1f}")
        check("client alive after world shot", client_proc.poll() is None)
        press(env, "F2")
        time.sleep(3)
        log("settling 30s more...")
        time.sleep(30)
        focus_window(env, wid)
        shot(env, out, "02b-world-later")
        check(
            "world is live (frame changed over 30s)",
            md5_file(out / "02-world.png") != md5_file(out / "02b-world-later.png"),
        )

        # --- 9. BBS dashboard: open with '0', dismiss intro, close to world ---
        focus_window(env, wid)
        time.sleep(0.5)
        press(env, "0")
        time.sleep(12)
        shot(env, out, "03-dashboard-0")
        luma03 = mean_luma(out / "03-dashboard-0.png")
        check("dashboard opened (dark overlay state)", luma03 < 80, f"luma={luma03:.1f}")

        # The first Escape is consumed by the dashboard's intro overlay: it
        # dismisses the intro while the dashboard stays open (a deterministic
        # two-step close observed across runs). This shot proves the UI reacts
        # to input; the while-behind-dashboard frame is stable, so a changed
        # md5 means the UI itself changed.
        focus_window(env, wid)
        press(env, "Escape")
        time.sleep(3)
        shot(env, out, "03b-after-first-escape")
        luma03b = mean_luma(out / "03b-after-first-escape.png")
        check(
            "dashboard reacted to first Escape (intro dismissed)",
            md5_file(out / "03b-after-first-escape.png")
            != md5_file(out / "03-dashboard-0.png"),
            f"luma={luma03b:.1f}",
        )

        # The first Escape can be swallowed by a focused overlay/intro element,
        # so retry until the world is visible again (luma back above 80).
        focus_window(env, wid)
        luma04 = 0.0
        for attempt in range(1, 4):
            press(env, "Escape")
            time.sleep(3)
            shot(env, out, "04-after-escape")
            luma04 = mean_luma(out / "04-after-escape.png")
            log(f"close attempt {attempt}: luma={luma04:.1f}")
            if luma04 > 80:
                break
            focus_window(env, wid)
        check("dashboard closed back to world (Escape)", luma04 > 80, f"luma={luma04:.1f}")

        # --- 10. collect artifacts ---
        f2_dir = md / "screenshots"
        if f2_dir.is_dir():
            for p in sorted(f2_dir.glob("*.png")):
                shutil.copyfile(p, out / f"f2-{p.name}")
        if latest_log.exists():
            shutil.copyfile(latest_log, out / "client-latest.log")
        if server_log_path.exists():
            shutil.copyfile(server_log_path, out / "server.log")
        crash_dir = md / "crash-reports"
        if crash_dir.is_dir():
            for p in sorted(crash_dir.glob("*.txt")):
                shutil.copyfile(p, out / p.name)

        f2_files = sorted(out.glob("f2-*.png"))
        f2_ok = bool(f2_files) and f2_files[-1].stat().st_size > 5000
        if f2_ok:
            f2_ok = mean_luma(f2_files[-1]) > 80
        check("BBS F2 screenshot captured via TextureReadback", f2_ok)
        check("client alive at end", client_proc.poll() is None)

        failed = [name for name, ok in CHECKS if not ok]
        if failed:
            exit_code = 1
            log(f"RESULT: FAILURE - {len(failed)}/{len(CHECKS)} checks failed: {failed}")
        else:
            exit_code = 0
            log(f"RESULT: SUCCESS - all {len(CHECKS)} checks passed")

    except Exception as e:  # noqa: BLE001
        import traceback

        log(f"ERROR: {e}")
        log(traceback.format_exc())
        exit_code = 1

    finally:
        stop_process(client_proc, "client", timeout=20)
        if server_proc is not None and server_proc.poll() is None:
            try:
                server_proc.stdin.write("stop\n")
                server_proc.stdin.flush()
                server_proc.wait(timeout=30)
            except Exception:  # noqa: BLE001
                stop_process(server_proc, "server", timeout=10)
        if server_log_f:
            server_log_f.close()
        stop_process(xvfb_proc, "xvfb", timeout=5)

        # best-effort log collection even on failure
        try:
            latest_log = md / "logs" / "latest.log"
            if latest_log.exists():
                shutil.copyfile(latest_log, out / "client-latest.log")
            if server_log_path.exists():
                shutil.copyfile(server_log_path, out / "server.log")
        except OSError:
            pass

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
