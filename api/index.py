from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
import threading
from urllib.parse import parse_qs, urlparse
import urllib.request

BASE_DIR = Path(__file__).resolve().parent.parent
HTML_FILE = BASE_DIR / "index.html"
STATE_FILE = BASE_DIR / "sorteo_estado.json"
TEMP_FILE = BASE_DIR / "sorteo_estado.tmp"

FAMILIA = [
    "Fer", "Rebe", "Kelly", "Sebas", "Chio",
    "Pato", "Zamy", "Zabdy", "Abuelito", "Abuelita",
]

REDIS_URL = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")

_lock = threading.Lock()
_rng = secrets.SystemRandom()


def crear_sorteo_oficial(participantes: list[str]) -> dict:
    mezclados = participantes.copy()
    _rng.shuffle(mezclados)
    total = len(mezclados)
    asignaciones = {mezclados[i]: mezclados[(i + 1) % total] for i in range(total)}
    return {
        "participantes": sorted(participantes),
        "asignaciones": asignaciones,
        "bloqueados": [],
    }


def redis_cmd(*args: str):
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(list(args)).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {REDIS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8")).get("result")


def obtener_config_nube() -> dict:
    crudo = redis_cmd("GET", "amigo_secreto:config")
    if crudo:
        return json.loads(crudo)
    nuevo = crear_sorteo_oficial(FAMILIA)
    redis_cmd("SET", "amigo_secreto:config", json.dumps(nuevo, ensure_ascii=False), "NX")
    return json.loads(redis_cmd("GET", "amigo_secreto:config"))


def guardar_estado_atomico(estado: dict) -> None:
    contenido = json.dumps(estado, indent=2, ensure_ascii=False)
    TEMP_FILE.write_text(contenido, encoding="utf-8")
    os.replace(TEMP_FILE, STATE_FILE)


def cargar_estado_local(reiniciar: bool = False) -> dict:
    if reiniciar and STATE_FILE.exists():
        STATE_FILE.unlink()
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    estado = crear_sorteo_oficial(FAMILIA)
    guardar_estado_atomico(estado)
    return estado


class handler(BaseHTTPRequestHandler):
    def _json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        ruta = parsed.path.rstrip("/") or "/"
        route_param = parse_qs(parsed.query).get("route", [""])[0]

        if ruta == "/" and not route_param:
            html = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return

        if ruta == "/api/estado" or route_param == "estado":
            if REDIS_URL and REDIS_TOKEN:
                config = obtener_config_nube()
                bloqueados = redis_cmd("SMEMBERS", "amigo_secreto:bloqueados") or []
                disponibles = len(config["participantes"]) - len(bloqueados)
                self._json(200, {
                    "participantes": config["participantes"],
                    "bloqueados": bloqueados,
                    "disponibles": disponibles,
                })
                return

            if os.environ.get("VERCEL"):
                self._json(500, {"error": "Falta conectar Upstash Redis en Vercel Storage."})
                return

            with _lock:
                estado = cargar_estado_local()
                disponibles = len(estado["participantes"]) - len(estado["bloqueados"])
                self._json(200, {
                    "participantes": estado["participantes"],
                    "bloqueados": estado["bloqueados"],
                    "disponibles": disponibles,
                })
            return

        self._json(404, {"error": "Ruta no encontrada"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        ruta = parsed.path.rstrip("/")
        route_param = parse_qs(parsed.query).get("route", [""])[0]

        if ruta != "/api/jugar" and route_param != "jugar":
            self._json(404, {"error": "Ruta no encontrada"})
            return

        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        dador = str(body.get("dador", "")).strip()

        if REDIS_URL and REDIS_TOKEN:
            config = obtener_config_nube()
            if dador not in config["asignaciones"]:
                self._json(400, {"error": "Participante no valido."})
                return
            if redis_cmd("SADD", "amigo_secreto:bloqueados", dador) == 0:
                self._json(409, {"error": f"{dador} ya descubrio su amigo secreto y esta cerrado."})
                return
            self._json(200, {"dador": dador, "receptor": config["asignaciones"][dador]})
            return

        if os.environ.get("VERCEL"):
            self._json(500, {"error": "Falta conectar Upstash Redis en Vercel Storage."})
            return

        with _lock:
            estado = cargar_estado_local()
            if dador not in estado["asignaciones"]:
                self._json(400, {"error": "Participante no valido."})
                return
            if dador in estado["bloqueados"]:
                self._json(409, {"error": f"{dador} ya descubrio su amigo secreto y esta cerrado."})
                return

            estado["bloqueados"].append(dador)
            guardar_estado_atomico(estado)
            self._json(200, {"dador": dador, "receptor": estado["asignaciones"][dador]})

    def log_message(self, format: str, *args) -> None:
        return


if __name__ == "__main__":
    reiniciar_historial = "--reiniciar" in sys.argv
    cargar_estado_local(reiniciar=reiniciar_historial)
    server = ThreadingHTTPServer(("127.0.0.1", 8000), handler)
    print("Sorteo OFICIAL local activo en http://127.0.0.1:8000")
    server.serve_forever()