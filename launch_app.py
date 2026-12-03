import os
import signal
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FRONTEND_DIR = ROOT / "frontend"
HOST = os.environ.get("HOST", "127.0.0.1")
BACKEND_PORT = int(os.environ.get("PORT", "8501"))
FRONTEND_PORT = int(os.environ.get("FRONTEND_PORT", "3000"))


def find_node_exe() -> str:
    local_node = ROOT / ".node" / "node.exe"
    if local_node.exists():
        return str(local_node)
    return "node"


def wait_for_http(url: str, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if 200 <= resp.status < 500:
                    return True
        except Exception:
            pass
        time.sleep(0.15)
    return False


def start_ollama_async() -> None:
    setup_ps1 = ROOT / "setup_ollama.ps1"
    if not setup_ps1.exists():
        return
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(setup_ps1),
            ],
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except Exception:
        pass


def terminate_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            proc.terminate()
    except Exception:
        pass


def main() -> int:
    t0 = time.time()
    env = os.environ.copy()
    env["HOST"] = HOST
    env["PORT"] = str(BACKEND_PORT)
    env["BACKEND_PORT"] = str(BACKEND_PORT)
    env["FRONTEND_PORT"] = str(FRONTEND_PORT)
    env["JOBFINDER_OPEN_BROWSER"] = "0"
    env["JOBFINDER_MANAGE_OLLAMA"] = "1"

    node_dir = ROOT / ".node"
    if node_dir.exists():
        env["PATH"] = str(node_dir) + os.pathsep + env.get("PATH", "")

    # Prepara/verifica Ollama en segundo plano para no retrasar el inicio
    start_ollama_async()

    print("Iniciando JobFinder PY (modo rapido, ventana unica)...")

    backend_proc: subprocess.Popen | None = None
    frontend_proc: subprocess.Popen | None = None

    try:
        # 1. Inicia Backend Python (Flask) en el mismo CMD sin abrir ventana extra
        backend_proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app.py")],
            cwd=str(ROOT),
            env=env,
        )

        # 2. Inicia Frontend Next.js llamando directo a node.exe (mas rapido que npm.cmd)
        next_bin = FRONTEND_DIR / "node_modules" / "next" / "dist" / "bin" / "next"
        node_exe = find_node_exe()
        if next_bin.exists():
            frontend_cmd = [
                node_exe,
                str(next_bin),
                "start",
                "-p",
                str(FRONTEND_PORT),
                "-H",
                HOST,
            ]
        else:
            npm_cmd = str(node_dir / "npm.cmd") if (node_dir / "npm.cmd").exists() else "npm.cmd"
            frontend_cmd = [npm_cmd, "run", "start", "--", "-p", str(FRONTEND_PORT), "-H", HOST]

        frontend_proc = subprocess.Popen(
            frontend_cmd,
            cwd=str(FRONTEND_DIR),
            env=env,
        )

        # 3. Espera en paralelo a que ambos puertos respondan
        backend_ok = wait_for_http(f"http://{HOST}:{BACKEND_PORT}/api/me", timeout=25.0)
        frontend_ok = wait_for_http(f"http://{HOST}:{FRONTEND_PORT}/login", timeout=25.0)

        elapsed = time.time() - t0
        if backend_ok and frontend_ok:
            url = f"http://{HOST}:{FRONTEND_PORT}/login?fresh=1"
            print(f"\nJobFinder PY listo en {elapsed:.1f}s -> {url}")
            print("Mantene esta ventana abierta mientras lo usas. Presiona Ctrl+C para cerrar.\n")
            webbrowser.open(url)
        else:
            print(
                f"\nAviso: alguno de los servicios tardo mas de lo esperado "
                f"(backend={'OK' if backend_ok else 'PENDIENTE'}, frontend={'OK' if frontend_ok else 'PENDIENTE'})."
            )

        while True:
            if backend_proc.poll() is not None:
                print("\nEl servidor backend se detuvo.")
                break
            if frontend_proc.poll() is not None:
                print("\nEl servidor frontend se detuvo.")
                break
            time.sleep(0.5)

    except KeyboardInterrupt:
        print("\nCerrando JobFinder PY...")
    finally:
        terminate_proc(frontend_proc)
        terminate_proc(backend_proc)

    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    raise SystemExit(main())
