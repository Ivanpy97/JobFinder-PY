"""Ensure Node.js is available locally in .node/ when not installed globally on Windows."""
import io
import json
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NODE_DIR = ROOT / ".node"


def main() -> int:
    if (NODE_DIR / "node.exe").is_file() or shutil.which("node"):
        print("Node.js listo.")
        return 0

    print("Node.js no esta instalado en el sistema. Descargando Node.js 22 LTS portable en .node ...")
    try:
        idx_req = urllib.request.Request("https://nodejs.org/dist/index.json", headers={"User-Agent": "JobFinderPY/1.0"})
        releases = json.loads(urllib.request.urlopen(idx_req, timeout=20).read().decode("utf-8"))
        lts = next(r for r in releases if r.get("lts") and r["version"].startswith("v22."))
        ver = lts["version"]
        url = f"https://nodejs.org/dist/{ver}/node-{ver}-win-x64.zip"
        print(f"Descargando {ver} desde nodejs.org ...")
        req = urllib.request.Request(url, headers={"User-Agent": "JobFinderPY/1.0"})
        data = urllib.request.urlopen(req, timeout=180).read()
        tmp = ROOT / "_tmp_node_install"
        if tmp.exists():
            shutil.rmtree(tmp)
        if NODE_DIR.exists():
            shutil.rmtree(NODE_DIR)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            top = zf.namelist()[0].split("/")[0]
            zf.extractall(tmp)
            shutil.move(str(tmp / top), str(NODE_DIR))
        shutil.rmtree(tmp, ignore_errors=True)
        print(f"Node.js {ver} instalado localmente en .node")
        return 0
    except Exception as exc:
        print(f"Error al descargar Node.js portable: {exc}")
        print("Podes instalar Node.js manualmente desde https://nodejs.org/")
        return 1


if __name__ == "__main__":
    sys.exit(main())
