"""Front local multi-repo: ramas, servicios y perfiles de trabajo."""

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
import tomllib
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import psutil
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel


def ensure_std_fds() -> None:
    """Si a devws lo lanzan con stdin/stdout/stderr cerrados (p. ej. desde un
    terminal o una herramienta que ya los cerro), ocupa esos fd con /dev/null.
    Si no, el primer fichero que se abra cae en el fd 0 y cualquier hijo que los
    herede (o el propio servidor) falla con "Bad file descriptor"."""
    for fd in (0, 1, 2):
        try:
            os.fstat(fd)
        except OSError:
            null = os.open(os.devnull, os.O_RDWR)
            if null != fd:
                os.dup2(null, fd)
                os.close(null)


ensure_std_fds()

ROOT = Path(__file__).resolve().parent
WORKSPACE_ROOT = ROOT.parent
CONFIG = tomllib.load(open(ROOT / "config.toml", "rb"))
STATE_FILE = ROOT / "state.json"
LOGS_DIR = ROOT / "logs"
PROFILES_DIR = ROOT / "profiles"
WT_DIR = ROOT / "worktrees"
WEB_PORT = CONFIG.get("meta", {}).get("web_port", 5000)

NAME_RE = r"[A-Za-z0-9._-]+"

_lock = threading.RLock()


@asynccontextmanager
async def lifespan(_app):
    # el MCP (al final del fichero) necesita su gestor de sesiones vivo
    async with mcp.session_manager.run():
        yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Solo peticiones a 127.0.0.1/localhost desde la propia UI: cualquier web
    abierta en el navegador podria si no lanzar POSTs (CSRF / DNS rebinding)."""
    allowed = {f"127.0.0.1:{WEB_PORT}", f"localhost:{WEB_PORT}"}
    origin = request.headers.get("origin")
    if request.headers.get("host") not in allowed or (origin and origin.split("://", 1)[-1] not in allowed):
        return JSONResponse({"detail": "origen no permitido"}, status_code=403)
    return await call_next(request)


def load_state() -> dict:
    # bajo _lock: en Windows el replace de save_state falla (acceso denegado)
    # si otro hilo tiene el fichero abierto leyendo
    with _lock:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text())
    return {"services": {}}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


@contextmanager
def state_tx():
    """load → modificar → save bajo _lock, para no pisar cambios de otros hilos.
    No hacer dentro nada lento (git, kill, esperas de puerto)."""
    with _lock:
        state = load_state()
        state.setdefault("services", {})
        yield state
        save_state(state)


def check_name(name: str, what: str) -> str:
    if not re.fullmatch(NAME_RE, name) or "__" in name:
        raise HTTPException(400, f"nombre de {what} invalido: {name!r} (usa letras, numeros, _ . - y sin '__')")
    return name


def repos() -> list[dict]:
    return CONFIG.get("repos", [])


def services() -> list[dict]:
    return CONFIG.get("services", [])


def repo_path(name: str) -> Path:
    for r in repos():
        if r["name"] == name:
            return (WORKSPACE_ROOT / Path(r["path"]).expanduser()).resolve()
    raise HTTPException(404, f"repo desconocido: {name}")


def service(name: str) -> dict:
    for s in services():
        if s["name"] == name:
            return s
    raise HTTPException(404, f"servicio desconocido: {name}")


def git(repo_dir: Path, *args: str, timeout: int = 90, cancellable: bool = False) -> str:
    """cancellable: si se pide parar el trabajo en curso, se mata git (solo
    para operaciones que se pueden cortar sin dejar nada a medias: fetch)."""
    cmd = ["git", "-C", str(repo_dir), *args]
    if not cancellable:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL)
        rc, out, err = res.returncode, res.stdout, res.stderr
    else:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                stdin=subprocess.DEVNULL)
        rc, out, err = run_cancellable(proc, timeout)
    if rc != 0:
        raise RuntimeError(git_msg(err.strip() or out.strip()))
    return out


def place(path: str | Path) -> str:
    """Una carpeta dicha para el usuario: la original de un repo, el worktree de
    un espacio o, si no es de devws, su ruta (con ~)."""
    d = Path(path).resolve()
    if d.parent == WT_DIR.resolve() and "__" in d.name:
        return f"el espacio {d.name.partition('__')[0]}"
    for r in repos():
        if repo_path(r["name"]) == d:
            return f"la carpeta original de {r['name']}"
    home = str(Path.home())
    return "~" + str(d)[len(home):] if str(d).startswith(home + os.sep) else str(d)


def git_msg(err: str) -> str:
    """Error de git en español y sin rutas de devws (lo leen la UI y el MCP).
    Lo que no se reconoce se deja como viene, sin el prefijo fatal:/error:."""
    if m := re.search(r"'([^']+)' is already (?:checked out|used by worktree) at '([^']+)'", err):
        return f"la rama {m[1]} ya está abierta en {place(m[2])}"
    if "would be overwritten by" in err:
        return "hay cambios sin commitear que se perderían; haz commit o stash antes"
    if m := re.search(r"pathspec '([^']+)' did not match|invalid reference: (\S+)", err):
        return f"no existe la rama {m[1] or m[2]}"
    if re.search(r"Could not resolve host|Failed to connect|Connection (?:refused|timed out)|Operation timed out", err):
        return "no se pudo conectar con el remoto (¿sin red o sin VPN?)"
    if re.search(r"Authentication failed|could not read Username|Permission denied \(publickey\)|Access denied", err):
        return "el remoto ha rechazado las credenciales"
    return re.sub(r"^(?:fatal|error): ", "", err, flags=re.M)


def branch_busy(name: str, branch: str, other: str) -> str:
    """Rama abierta en otro working tree: que pasa y como seguir."""
    where = place(other)
    if where == f"la carpeta original de {name}":
        way = (f"deja {name} fuera del espacio (sus servicios correrán desde la carpeta original, "
               f"que ya está en {branch}), ponlo en solo lectura o usa una rama nueva")
    else:
        way = f"ponlo en solo lectura, usa una rama nueva o deja {name} fuera del espacio"
    return f"{name}: la rama {branch} ya está abierta en {where}; {way}"


# --- cortar el trabajo en curso ----------------------------------------------
# Solo hay un trabajo (arrancar / preparar / instalar / parar) a la vez, en su
# hilo. "Parar" lo corta: se marca _job_cancel y el hilo lo nota en el siguiente
# paso, mata el proceso que este esperando (git fetch, instalador) o deja de
# esperar a un puerto. Las peticiones normales no se ven afectadas.
_job_lock = threading.RLock()     # empezar / acabar / cortar trabajos, sin carreras
_job_cancel = threading.Event()
_job_thread: threading.Thread | None = None
_stop_after: str | None = None    # perfil a parar en cuanto se corte el trabajo


class JobCancelled(Exception):
    pass


def cancel_requested() -> bool:
    return _job_cancel.is_set() and threading.current_thread() is _job_thread


def run_cancellable(proc: subprocess.Popen, timeout: float) -> tuple[int, str, str]:
    """Espera a proc; lo mata (con sus hijos) si se corta el trabajo o vence el timeout."""
    deadline = time.time() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.3)
            return proc.returncode, out or "", err or ""
        except subprocess.TimeoutExpired:
            if cancel_requested() or time.time() > deadline:
                kill_process(proc.pid)
                proc.communicate()
                if cancel_requested():
                    raise JobCancelled()
                raise subprocess.TimeoutExpired(proc.args, timeout)


def tcp_conns() -> list[tuple[int, int, str]]:
    """(puerto local, pid, estado) de los sockets TCP visibles."""
    try:
        return [(c.laddr.port, c.pid, c.status)
                for c in psutil.net_connections("tcp") if c.laddr and c.pid]
    except psutil.AccessDenied:
        # macOS sin root: solo se pueden ver los sockets de procesos propios
        out = []
        for proc in psutil.process_iter():
            try:
                out += [(c.laddr.port, proc.pid, c.status)
                        for c in proc.net_connections("tcp") if c.laddr]
            except psutil.Error:
                continue
        return out


def port_pids(port: int, conns: list | None = None) -> list[int]:
    conns = tcp_conns() if conns is None else conns
    return sorted({pid for p, pid, st in conns if p == port and st == psutil.CONN_LISTEN})


def port_server_pids(port: int) -> list[int]:
    """Pids que parecen servidores en el puerto pero sin socket LISTEN (p. ej.
    CLOSED de un uvicorn zombi): no aceptan conexiones pero sí bloquean el
    bind (address already in use). Ignora conexiones ESTABLISHED y los pids
    propios de devws."""
    return sorted({pid for p, pid, st in tcp_conns()
                   if p == port and st != psutil.CONN_ESTABLISHED
                   and pid not in (os.getpid(), os.getppid())})


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def pid_alive(pid: int) -> bool:
    # ojo: os.kill(pid, 0) en Windows MATA el proceso; psutil es portable
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def wait_port(port: int, timeout: float = 60.0, proc: subprocess.Popen | None = None) -> bool:
    """Espera a que el puerto responda. Deja de esperar si el proceso `proc`
    termina (no va a abrirlo nunca) o si se corta el trabajo en curso."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        if (proc is not None and proc.poll() is not None) or cancel_requested():
            return port_open(port)
        time.sleep(0.5)
    return False


class CheckoutItem(BaseModel):
    repo: str
    branch: str
    base: str | None = None


class CheckoutReq(BaseModel):
    items: list[CheckoutItem]


class ProfileIn(BaseModel):
    name: str
    repos: dict[str, str]
    services: list[str] = []
    worktree: bool = False
    # rama de partida para las ramas que aun no existen (repo -> rama base)
    bases: dict[str, str] = {}
    # repos en solo lectura: worktree detached en lo ultimo de origin/<rama>
    # (varios espacios pueden seguir la misma rama a la vez); solo con worktree
    readonly: list[str] = []
    # entorno fijo (p. ej. desa, inte): rama de todos sus repos (en `repos`, las
    # excepciones). Siempre worktree y en solo lectura; ver check_profile
    env_branch: str | None = None
    # librerias del espacio que sus consumidores usan en su version publicada
    # (del indice de paquetes) en vez del codigo local; por defecto, el local
    published_libs: list[str] = []
    # variables de entorno del espacio: pisan las del .env (y las del entorno de
    # devws) de todos sus servicios; service_env, solo las de un servicio (y
    # pisan a su vez las de env)
    env: dict[str, str] = {}
    service_env: dict[str, dict[str, str]] = {}


class SpaceEnv(BaseModel):
    env: dict[str, str] = {}
    service_env: dict[str, dict[str, str]] = {}


def repo_status(name: str) -> dict:
    p = repo_path(name)
    current = git(p, "branch", "--show-current").strip()
    dirty = bool(git(p, "status", "--porcelain").strip())
    local = git(p, "branch", "--format=%(refname:short)").split()
    remote = [b.replace("origin/", "").strip()
              for b in git(p, "branch", "-r", "--format=%(refname:short)").split()
              if b.startswith("origin/") and "HEAD" not in b]
    open_at, wts = repo_worktrees(name, p)
    return {
        "name": name,
        "current": current or None,
        "dirty": dirty,
        "branches": sorted(set(local) | set(remote)),
        "open": open_at,
        "worktrees": wts,
    }


def repo_worktrees(name: str, p: Path) -> tuple[dict, dict]:
    """(rama -> donde esta abierta, espacio -> estado de su worktree), segun git
    worktree list. Donde: {"where": "original"}, {"where": "space", "space": ...}
    o {"where": "other", "dir": ...}. Estado: rama real (None si detached, como
    en solo lectura) y ficheros sin commitear."""
    open_at, wts = {}, {}
    for block in git(p, "worktree", "list", "--porcelain").split("\n\n"):
        info = dict(line.partition(" ")[::2] for line in block.splitlines() if line)
        if "worktree" not in info or "prunable" in info:
            continue
        d = Path(info["worktree"]).resolve()
        branch = info["branch"].removeprefix("refs/heads/") if "branch" in info else None
        prof, _, rname = d.name.partition("__")
        if d == p:
            where = {"where": "original"}
        elif d.parent == WT_DIR.resolve() and rname == name:
            where = {"where": "space", "space": prof}
            wts[prof] = {"branch": branch, "dirty": wt_dirty(d)}
        else:
            where = {"where": "other", "dir": place(d)}
        if branch:
            open_at[branch] = where
    return open_at, wts


@app.get("/api/repos")
def api_repos():
    out = []
    for r in repos():
        try:
            st = repo_status(r["name"])
            st["kind"] = r["kind"]
            st["startup"] = repo_startup(r["name"])
            st["install"] = install_cmd(r)
            lib = next((l for l in CONFIG.get("libraries", []) if l["name"] == r["name"]), None)
            if lib:
                st["consumers"] = lib.get("consumers", [])
            out.append(st)
        except Exception as e:
            out.append({"name": r["name"], "error": str(e)})
    return out


def toml_str(s: str) -> str:
    out = ['"']
    for c in s:
        if c == '"':
            out.append('\\"')
        elif c == "\\":
            out.append("\\\\")
        elif c == "\n":
            out.append("\\n")
        elif c == "\t":
            out.append("\\t")
        elif ord(c) < 0x20 or ord(c) == 0x7f:
            out.append(f"\\u{ord(c):04X}")
        else:
            out.append(c)
    return "".join(out) + '"'


class ServiceIn(BaseModel):
    name: str
    port: int
    # lista de argumentos, o una linea que se parte como en la shell
    cmd: list[str] | str


class StartupIn(BaseModel):
    """Como se arranca un repo: un servicio, o es una libreria (sus consumidores),
    y como se instalan sus dependencias en un worktree (install; [] = nada)."""
    service: ServiceIn | None = None
    library: list[str] | None = None
    install: list[str] | str | None = None


DEFAULT_INSTALL = {"python": ["uv", "sync"], "npm": ["npm", "install", "--no-audit", "--no-fund"]}


def install_cmd(repo: dict) -> list[str]:
    """Instalador de dependencias del repo: el de config.toml o el de su kind."""
    if "install" in repo:
        return repo["install"]
    return DEFAULT_INSTALL.get(repo.get("kind", "python"), DEFAULT_INSTALL["python"])


def split_cmd(cmd: list[str] | str, what: str) -> list[str]:
    try:
        out = shlex.split(cmd) if isinstance(cmd, str) else cmd
    except ValueError as e:
        raise HTTPException(400, f"{what} invalido: {e}")
    if not all(c.strip() for c in out):
        raise HTTPException(400, f"{what} con argumentos vacios")
    return out


def install_value(kind: str, install: list[str] | str) -> list[str] | None:
    """Valor de install para [[repos]]; None si es el de su kind (no se escribe)."""
    cmd = split_cmd(install, "instalador de dependencias")
    return None if cmd == DEFAULT_INSTALL.get(kind) else cmd


def install_line(kind: str, install: list[str] | str | None) -> str:
    """Linea install = [...] para un [[repos]] nuevo; vacia si es la de su kind."""
    v = None if install is None else install_value(kind, install)
    return "" if v is None else f"install = {toml_value(v)}\n"


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return toml_str(v)
    return "[" + ", ".join(toml_value(x) for x in v) + "]"


class RepoIn(StartupIn):
    name: str
    path: str
    kind: str = "python"


def repo_startup(name: str) -> str | None:
    if any(s["repo"] == name for s in services()):
        return "service"
    if any(l["name"] == name for l in CONFIG.get("libraries", [])):
        return "library"
    return None


def startup_block(repo: str, st: StartupIn) -> tuple[str, str]:
    """Valida el arranque y devuelve (tabla, bloque TOML) para config.toml."""
    if (st.service is None) == (st.library is None):
        raise HTTPException(400, "indica un servicio o que es una libreria (uno de los dos)")
    if st.service is not None:
        s = st.service
        check_name(s.name, "servicio")
        if any(x["name"] == s.name for x in services()):
            raise HTTPException(409, f"servicio ya existe: {s.name}")
        if not 0 < s.port < 65536:
            raise HTTPException(400, f"puerto invalido: {s.port}")
        clash = next((x["name"] for x in services() if x["port"] == s.port), None)
        if clash:
            raise HTTPException(409, f"el puerto {s.port} ya lo usa el servicio {clash}")
        cmd = split_cmd(s.cmd, "comando")
        if not cmd:
            raise HTTPException(400, "falta el comando de arranque")
        return "services", (f"[[services]]\nname = {toml_str(s.name)}\nrepo = {toml_str(repo)}\n"
                            f"port = {s.port}\ncmd = [{', '.join(toml_str(c) for c in cmd)}]\n")
    known = {r["name"] for r in repos()}
    consumers = list(dict.fromkeys(st.library))
    for c in consumers:
        if c == repo:
            raise HTTPException(400, "una libreria no puede consumirse a si misma")
        if c not in known:
            raise HTTPException(404, f"repo desconocido: {c}")
    return "libraries", (f"[[libraries]]\nname = {toml_str(repo)}\n"
                         f"consumers = [{', '.join(toml_str(c) for c in consumers)}]\n")


# --- config.toml: edicion por bloques [[tabla]], siempre bajo _lock ----------

def config_lines() -> list[str]:
    return (ROOT / "config.toml").read_text().splitlines(keepends=True)


def write_config(lines: list[str]) -> None:
    """Escritura atomica: .tmp → validar con tomllib → replace → recargar CONFIG."""
    text = "".join(lines)
    try:
        new = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise HTTPException(400, f"config.toml quedaria invalido: {e}")
    cfg_file = ROOT / "config.toml"
    tmp = cfg_file.with_suffix(".toml.tmp")
    tmp.write_text(text)
    tmp.replace(cfg_file)
    CONFIG.clear()
    CONFIG.update(new)


def block_end(lines: list[str], start: int) -> int:
    """Fin del bloque que empieza en `start`: el siguiente header, sin los
    comentarios y blancos que lo preceden (son del bloque siguiente)."""
    j = next((k for k in range(start + 1, len(lines)) if lines[k].strip().startswith("[")), len(lines))
    while j > start + 1 and (not lines[j - 1].strip() or lines[j - 1].lstrip().startswith("#")):
        j -= 1
    return j


def table_starts(lines: list[str], table: str) -> list[int]:
    return [i for i, l in enumerate(lines) if l.strip() == f"[[{table}]]"]


def insert_block(lines: list[str], table: str, block: str, after: tuple[str, ...] = ()) -> None:
    """Inserta `block` tras el ultimo [[table]] (si no hay, tras el ultimo de
    `after`, o al final): el orden de los [[services]] es el de arranque."""
    pos = len(lines)
    for t in (table, *after):
        starts = table_starts(lines, t)
        if starts:
            pos = block_end(lines, starts[-1])
            break
    if pos and not lines[pos - 1].endswith("\n"):
        lines[pos - 1] += "\n"
    lines[pos:pos] = ["\n", block]


def remove_block(lines: list[str], table: str, name: str) -> bool:
    for s in table_starts(lines, table):
        e = block_end(lines, s)
        try:
            found = tomllib.loads("".join(lines[s + 1:e])).get("name") == name
        except tomllib.TOMLDecodeError:
            continue
        if found:
            if s > 0 and not lines[s - 1].strip():
                s -= 1
            del lines[s:e]
            return True
    return False


def find_block(lines: list[str], table: str, name: str) -> tuple[int, int]:
    for s in table_starts(lines, table):
        e = block_end(lines, s)
        try:
            if tomllib.loads("".join(lines[s + 1:e])).get("name") == name:
                return s, e
        except tomllib.TOMLDecodeError:
            continue
    raise HTTPException(404, f"no se encontro el bloque de {name} en config.toml")


def set_key(lines: list[str], table: str, name: str, key: str, value) -> None:
    """Pone key = value en el bloque [[table]] de `name` (None = quitar la clave).
    Edita solo esa clave: se conservan comentarios y orden del resto del bloque."""
    s, e = find_block(lines, table, name)
    k = next((i for i in range(s + 1, e) if lines[i].split("=")[0].strip() == key), None)
    span = 0
    if k is not None:
        # el valor puede ocupar varias lineas (cmd = [\n ...\n]): hasta que parsee
        span = next((j - k for j in range(k + 1, e + 1)
                     if _parses("".join(lines[k:j]))), 1)
    new = [] if value is None else [f"{key} = {toml_value(value)}\n"]
    if k is not None:
        lines[k:k + span] = new
    elif new:
        if not lines[e - 1].endswith("\n"):
            lines[e - 1] += "\n"
        lines[e:e] = new


def _parses(text: str) -> bool:
    try:
        tomllib.loads(text)
        return True
    except tomllib.TOMLDecodeError:
        return False


def insert_startup(lines: list[str], table: str, block: str) -> None:
    insert_block(lines, table, block, after=("repos",) if table == "services" else ())


@app.post("/api/repos")
def api_repos_add(body: RepoIn):
    name = body.name.strip()
    if not re.fullmatch(NAME_RE, name):
        raise HTTPException(400, "nombre invalido (usa letras, numeros, _ . -)")
    path = body.path.strip()
    if not path:
        raise HTTPException(400, "falta el path")
    kind = body.kind if body.kind in ("python", "npm") else "python"
    if any(r["name"] == name for r in repos()):
        raise HTTPException(409, f"repo ya existe: {name}")
    # path absoluto (se admite ~); en config.toml se guarda ya resuelto. Los
    # relativos que ya hubiera en config.toml siguen valiendo (repo_path)
    d = Path(path).expanduser()
    if not d.is_absolute():
        raise HTTPException(400, f"el path tiene que ser absoluto (p. ej. {Path.home() / 'Proyectos' / 'mi-repo'})")
    d = d.resolve()
    if not (d / ".git").exists():
        raise HTTPException(400, f"no hay repo git en {d}")
    # sin arranque tambien se anade: la UI lo marca como pendiente de configurar
    startup = None
    if body.service is not None or body.library is not None:
        startup = startup_block(name, body)
    install = install_line(kind, body.install)
    with _lock:
        lines = config_lines()
        insert_block(lines, "repos", f"[[repos]]\nname = {toml_str(name)}\npath = {toml_str(d.as_posix())}\n"
                                     f"kind = {toml_str(kind)}\n{install}")
        if startup:
            insert_startup(lines, *startup)
        write_config(lines)
    return {"ok": True, "name": name, "startup": repo_startup(name)}


@app.post("/api/repos/{name}/startup")
def api_repos_startup(name: str, body: StartupIn):
    """Configura el arranque de un repo que aun no lo tiene."""
    if name not in {r["name"] for r in repos()}:
        raise HTTPException(404, f"repo desconocido: {name}")
    if repo_startup(name):
        raise HTTPException(409, f"{name} ya tiene arranque configurado (edita config.toml para cambiarlo)")
    table, block = startup_block(name, body)
    repo = next(r for r in repos() if r["name"] == name)
    with _lock:
        lines = config_lines()
        if body.install is not None:
            set_key(lines, "repos", name, "install", install_value(repo.get("kind", "python"), body.install))
        insert_startup(lines, table, block)
        write_config(lines)
    return {"ok": True, "name": name, "startup": repo_startup(name)}


def repo_config(name: str) -> dict:
    """Configuracion completa de un repo tal y como la usa devws."""
    r = next((r for r in repos() if r["name"] == name), None)
    if r is None:
        raise HTTPException(404, f"repo desconocido: {name}")
    lib = next((l for l in CONFIG.get("libraries", []) if l["name"] == name), None)
    p = repo_path(name)
    return {
        "name": name,
        "path": r["path"],
        "resolved_path": str(p),
        "kind": r.get("kind", "python"),
        "install": install_cmd(r),
        "install_is_default": "install" not in r,
        "copy": r.get("copy", []),
        "has_dotenv": (p / ".env").is_file(),
        "services": [{"name": s["name"], "port": s["port"], "cmd": s["cmd"]}
                     for s in services() if s["repo"] == name],
        "library": lib.get("consumers", []) if lib else None,
        "worktrees": sorted(prof for prof, w in wt_profiles().items() if name in w["repos"]),
    }


@app.get("/api/repos/{name}/config")
def api_repos_config(name: str):
    return repo_config(name)


class RepoUpdate(BaseModel):
    """Campos a cambiar de un repo (los que no vienen se quedan como estan).
    services: los servicios del repo por nombre (no se renombran)."""
    path: str | None = None
    kind: str | None = None
    install: list[str] | str | None = None
    copy_files: list[str] | None = None  # clave copy de config.toml
    services: list[ServiceIn] | None = None
    library: list[str] | None = None


def running_services_of(name: str) -> list[str]:
    own = [s["name"] for s in services() if s["repo"] == name]
    return [sid for sid, e in load_state()["services"].items()
            if e and pid_alive(e["pid"]) and sid.split("/")[-1] in own]


@app.put("/api/repos/{name}")
def api_repos_update(name: str, body: RepoUpdate):
    cur = repo_config(name)
    kind = body.kind if body.kind is not None else cur["kind"]
    if kind not in DEFAULT_INSTALL:
        raise HTTPException(400, f"tipo invalido: {kind} (python o npm)")
    edits: list[tuple[str, str, str, object]] = []  # (tabla, nombre, clave, valor)
    if body.path is not None and body.path.strip() != cur["path"]:
        d = Path(body.path.strip()).expanduser()
        if not d.is_absolute():
            raise HTTPException(400, "el path tiene que ser absoluto")
        d = d.resolve()
        if not (d / ".git").exists():
            raise HTTPException(400, f"no hay repo git en {d}")
        if cur["worktrees"] and d != Path(cur["resolved_path"]):
            raise HTTPException(409, f"tiene worktrees en {', '.join(cur['worktrees'])}: "
                                     "borralos antes de cambiar su carpeta")
        edits.append(("repos", name, "path", d.as_posix()))
    if body.kind is not None and kind != cur["kind"]:
        edits.append(("repos", name, "kind", kind))
    if body.install is not None:
        edits.append(("repos", name, "install", install_value(kind, body.install)))
    elif body.kind is not None and cur["install_is_default"] is False and cur["install"] == DEFAULT_INSTALL.get(kind):
        edits.append(("repos", name, "install", None))
    if body.copy_files is not None:
        copy = [c.strip() for c in body.copy_files if c.strip()]
        edits.append(("repos", name, "copy", copy or None))
    if body.services is not None:
        mine = {s["name"]: s for s in cur["services"]}
        for sv in body.services:
            if sv.name not in mine:
                raise HTTPException(404, f"{name} no tiene el servicio {sv.name}")
            if not 0 < sv.port < 65536:
                raise HTTPException(400, f"puerto invalido: {sv.port}")
            clash = next((x["name"] for x in services() if x["port"] == sv.port and x["name"] != sv.name), None)
            if clash:
                raise HTTPException(409, f"el puerto {sv.port} ya lo usa el servicio {clash}")
            cmd = split_cmd(sv.cmd, "comando")
            if not cmd:
                raise HTTPException(400, f"{sv.name}: falta el comando de arranque")
            edits += [("services", sv.name, "port", sv.port), ("services", sv.name, "cmd", cmd)]
    if body.library is not None:
        if cur["library"] is None:
            raise HTTPException(409, f"{name} no es una libreria")
        known = {r["name"] for r in repos()}
        bad = [c for c in body.library if c not in known or c == name]
        if bad:
            raise HTTPException(400, f"consumidores invalidos: {', '.join(bad)}")
        edits.append(("libraries", name, "consumers", list(dict.fromkeys(body.library))))
    with _lock:
        lines = config_lines()
        for table, n, key, value in edits:
            set_key(lines, table, n, key, value)
        write_config(lines)
    out = repo_config(name)
    if running_services_of(name) and body.services:
        out["warn"] = "los servicios arrancados siguen con la config anterior hasta relanzarlos"
    return out


@app.delete("/api/repos/{name}/startup")
def api_repos_startup_del(name: str):
    """Quita el arranque del repo (sus servicios o su bloque de libreria): queda
    pendiente de configurar. Los perfiles que tuvieran esos servicios los ignoran."""
    cur = repo_config(name)
    running = running_services_of(name)
    if running:
        raise HTTPException(409, f"tiene servicios arrancados: {', '.join(running)}; paralos antes")
    with _lock:
        lines = config_lines()
        for s in cur["services"]:
            remove_block(lines, "services", s["name"])
        remove_block(lines, "libraries", name)
        write_config(lines)
    return repo_config(name)


@app.delete("/api/repos/{name}")
def api_repos_del(name: str):
    if name not in {r["name"] for r in repos()}:
        raise HTTPException(404, "repo desconocido")
    # se quita con su arranque (sus [[services]] y su [[libraries]]), salvo si corre
    own = [s["name"] for s in services() if s["repo"] == name]
    running = running_services_of(name)
    if running:
        raise HTTPException(409, f"tiene servicios arrancados: {', '.join(running)}; paralos antes")
    libs = [l["name"] for l in CONFIG.get("libraries", []) if name in l.get("consumers", [])]
    if libs:
        raise HTTPException(409, f"consume la(s) libreria(s) {', '.join(libs)}: quitalo de alli antes")
    used = {prof for prof, w in wt_profiles().items() if name in w["repos"]}
    if used:
        raise HTTPException(409, f"en uso por perfil(s): {', '.join(sorted(used))}")
    with _lock:
        lines = config_lines()
        if not remove_block(lines, "repos", name):
            raise HTTPException(404, "no se encontro el bloque del repo en config.toml")
        for s in own:
            remove_block(lines, "services", s)
        remove_block(lines, "libraries", name)
        write_config(lines)
    return {"ok": True, "name": name}


def load_dotenv(repo_dir: Path) -> dict:
    f = repo_dir / ".env"
    env = {}
    if not f.exists():
        return env
    for line in f.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def ps_command(pid: int) -> str:
    try:
        return " ".join(psutil.Process(pid).cmdline())
    except psutil.Error:
        return ""


DEV_PROC_MARKERS = ("uvicorn", "node", "ng", "npm", "python", "fastapi")


def is_dev_proc(pid: int) -> bool:
    """Proceso de desarrollo si algun ejecutable/script de su cmdline se llama
    como un marcador (antes se buscaba subcadena: "ng" casaba con "settings")."""
    try:
        cmdline = psutil.Process(pid).cmdline()
    except psutil.Error:
        return False
    for tok in cmdline:
        base = Path(tok).name.lower().removesuffix(".exe").removesuffix(".cmd")
        if base in DEV_PROC_MARKERS or base.startswith(("python", "uvicorn")):
            return True
    return False

# "address already in use" en macOS (48), Linux (98) y Windows (10048)
ADDR_IN_USE = ("Errno 48", "Errno 98", "10048", "address already in use")


def kill_process(pid: int) -> None:
    """SIGTERM al proceso y a todos sus descendientes; SIGKILL a los que sigan vivos."""
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.Error:
        return
    for p in procs:
        try:
            p.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(procs, timeout=5)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=5)


def wait_port_free(port: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline and not cancel_requested():
        if not port_open(port):
            return True
        time.sleep(0.5)
    return not port_open(port)


def _ref_exists(repo_dir: Path, ref: str) -> bool:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "show-ref", "--verify", "--quiet", ref],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    return res.returncode == 0


def resolve_base(p: Path, name: str, branch: str, base: str | None) -> str:
    """Punto de partida de una rama nueva: origin/<base> (recien traida) o la
    rama local <base>; sin base, la rama por defecto de origin. Nunca el HEAD
    que tenga en ese momento el repo original."""
    if base:
        if _ref_exists(p, f"refs/remotes/origin/{base}"):
            return f"origin/{base}"
        if _ref_exists(p, f"refs/heads/{base}"):
            return base
        raise HTTPException(400, f"{name}: no existe la rama base {base}")
    if default := default_branch(p):
        return f"origin/{default}"
    raise HTTPException(400, f"{name}: {branch} no existe; indica desde que rama crearla")


def default_branch(p: Path) -> str | None:
    """Rama por defecto de origin (sin el origin/): la de origin/HEAD o, si el
    repo no la tiene (no se clono, se le anadio el remoto), main o master."""
    if _ref_exists(p, "refs/remotes/origin/HEAD"):
        try:
            return git(p, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip().removeprefix("origin/")
        except RuntimeError:
            pass
    return next((b for b in ("main", "master") if _ref_exists(p, f"refs/remotes/origin/{b}")), None)


# ramas de integracion: donde se mergean las features. Si origin tiene una, es
# el destino por defecto de las ramas de un espacio (de donde se trae lo nuevo
# y donde se mira si ya estan mergeadas), antes que la rama por defecto
INTEGRATION_BRANCHES = ("desa", "develop")


def integration_branch(p: Path) -> str | None:
    """Destino por defecto de una rama sin base: la primera de
    INTEGRATION_BRANCHES que este en origin o, si no, la rama por defecto."""
    return next((b for b in INTEGRATION_BRANCHES if _ref_exists(p, f"refs/remotes/origin/{b}")),
                None) or default_branch(p)


def is_ancestor(repo_dir: Path, a: str, b: str) -> bool:
    """El commit `a` ya esta en `b` (b es a o viene de a)."""
    return subprocess.run(["git", "-C", str(repo_dir), "merge-base", "--is-ancestor", a, b],
                          capture_output=True, stdin=subprocess.DEVNULL).returncode == 0


def ff_to_origin(p: Path, name: str, branch: str) -> str | None:
    """Antes de abrir una rama local que ya existe: si origin/<rama> va por
    delante y la local no tiene commits propios, la pone al dia (fast-forward).
    Si tiene commits propios sin subir y origin tambien ha avanzado, no se toca
    y se devuelve el aviso. Una rama abierta en algun working tree no se mueve:
    lo dejaria desfasado."""
    remote = f"refs/remotes/origin/{branch}"
    if not _ref_exists(p, remote) or branch_open_at(p, branch):
        return None
    local = git(p, "rev-parse", f"refs/heads/{branch}").strip()
    target = git(p, "rev-parse", remote).strip()
    if is_ancestor(p, target, local):  # al dia, o solo por delante (commits sin subir)
        return None
    if not is_ancestor(p, local, target):
        return (f"{name}: {branch} tiene commits sin subir y origin/{branch} también ha avanzado; "
                f"se abre la rama local sin lo nuevo de origin (haz pull para juntarlas)")
    git(p, "update-ref", f"refs/heads/{branch}", target, local)
    return None


def branch_start(p: Path, name: str, branch: str, base: str | None) -> tuple[list[str], str, str | None]:
    """(opciones, punto de partida, aviso) para checkout / worktree add de
    `branch`: rama local (puesta al dia con origin si se puede), rama de origin
    con tracking, o rama nueva sin tracking."""
    if _ref_exists(p, f"refs/heads/{branch}"):
        return [], branch, ff_to_origin(p, name, branch)
    if _ref_exists(p, f"refs/remotes/origin/{branch}"):
        return ["-b", branch], f"origin/{branch}", None
    return ["--no-track", "-b", branch], resolve_base(p, name, branch, base), None


def branch_open_at(p: Path, branch: str, exclude: Path | None = None) -> str | None:
    """Ruta del working tree (repo original u otro worktree) que tiene `branch`."""
    path = None
    for line in git(p, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and not (exclude and Path(path).resolve() == exclude.resolve()):
            return path
    return None


def do_checkout(name: str, branch: str, base: str | None = None) -> str | None:
    """Checkout en la carpeta original. Devuelve un aviso si la rama local no se
    pudo poner al dia con origin."""
    p = repo_path(name)
    current = git(p, "branch", "--show-current").strip()
    if current == branch:
        return None
    git(p, "fetch", "--prune", "--quiet", timeout=120, cancellable=True)
    if git(p, "status", "--porcelain").strip():
        raise HTTPException(409, f"{name} tiene cambios sin commitear en su carpeta original; "
                                 "haz commit o stash antes de cambiar de rama")
    opts, start, warn = branch_start(p, name, branch, base)
    git(p, "checkout", "-q", *opts, start)
    return warn


def _split_svc_id(svc_id: str) -> tuple[str | None, str]:
    if "/" in svc_id:
        prof, name = svc_id.split("/", 1)
        return prof, name
    return None, svc_id


def log_file_for(svc_id: str) -> Path:
    prof, name = _split_svc_id(svc_id)
    return LOGS_DIR / (f"{prof}--{name}.log" if prof else f"{name}.log")


def running_of_other_space(state: dict, my_prof: str | None) -> list[str]:
    """Servicios corriendo de OTRO espacio de trabajo (perfil distinto o base vs wt)."""
    out = []
    for name, entry in state.get("services", {}).items():
        if not entry or not pid_alive(entry["pid"]):
            continue
        prof, _ = _split_svc_id(name)
        if prof != my_prof:
            out.append(name)
    return out


def wt_link_github(name: str, d: Path) -> None:
    """.github (instrucciones de Copilot) esta en .gitignore: el worktree no lo
    materializa; enlazarlo desde el repo original para que siempre se vean."""
    src = repo_path(name) / ".github"
    dst = d / ".github"
    if src.is_dir() and not dst.exists() and not dst.is_symlink():
        try:
            dst.symlink_to(src)
        except OSError:
            pass


def wt_copy_ignored(name: str, d: Path) -> None:
    """Copia al worktree los ficheros ignorados por git que el repo declara en
    `copy` (config.toml). Nunca sobrescribe: el worktree puede tenerlos editados."""
    cfg = next((r for r in repos() if r["name"] == name), {})
    src_root = repo_path(name)
    for rel in cfg.get("copy", []):
        src, dst = src_root / rel, d / rel
        if not src.exists() or dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)


def wt_copy_env_paths(src_root: Path, d: Path) -> list[str]:
    """Rutas relativas del .env del repo original (p. ej. CONFIG_PATH=infra/
    environments/local) que git ignora y que el worktree no tiene: se copian del
    original para que el servicio arranque (sin ellas falla al leer su config).
    Nunca sobrescribe. Devuelve las copiadas."""
    out = []
    for v in load_dotenv(src_root).values():
        rel = Path(v)
        if not v or "://" in v or rel.is_absolute() or ".." in rel.parts or str(rel) == ".":
            continue
        src, dst = src_root / rel, d / rel
        if not src.exists() or dst.exists():
            continue
        ignored = subprocess.run(["git", "-C", str(src_root), "check-ignore", "-q", str(rel)],
                                 capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
        if ignored.returncode != 0:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        out.append(v)
    return out


def wt_dir_for(profile: str, repo: str) -> Path:
    return WT_DIR / f"{profile}__{repo}"


def local_libs(sid: str, state: dict | None = None) -> list[tuple[str, Path]]:
    """Librerias (python) que el servicio usa desde el codigo local de su espacio
    en vez de la version instalada en su venv: las de `[[libraries]]` de las que
    su repo es consumidor, que estan en el espacio (no en solo lectura) y que el
    perfil no pide publicadas (`published_libs`). Se ponen en el PYTHONPATH del
    servicio (`src/` si la libreria la tiene); al instalar las dependencias del
    consumidor, ademas, va editable en su venv (deps_install_local_libs).
    (nombre, carpeta)."""
    svc = service(sid.split("/")[-1])
    prof_name, prof = svc_profile(sid, state)
    if prof is None:
        return []
    return [(n, d / "src" if (d / "src").is_dir() else d) for n, d in space_libs(prof_name, prof, svc["repo"])]


def svc_profile(sid: str, state: dict | None = None) -> tuple[str | None, dict | None]:
    """Espacio al que pertenece el servicio: el de su id (perfil/servicio) o,
    para un servicio base, el espacio in-place activo si lo hay."""
    prof_name, _ = _split_svc_id(sid)
    if prof_name is None:
        prof_name = (state or load_state()).get("active_profile")
        prof = load_profile(prof_name) if prof_name else None
        if prof is None or prof.get("worktree"):
            return None, None
        return prof_name, prof
    return prof_name, load_profile(prof_name)


def space_env(sid: str, state: dict | None = None) -> dict[str, str]:
    """Variables que el espacio le pone al servicio por encima de su .env: las
    de `[env]` del perfil y, encima, las de `[service_env.<servicio>]`."""
    _, prof = svc_profile(sid, state)
    if prof is None:
        return {}
    return {**prof.get("env", {}), **prof.get("service_env", {}).get(sid.split("/")[-1], {})}


def space_libs(prof_name: str, prof: dict, consumer: str) -> list[tuple[str, Path]]:
    """Librerias python del espacio (no en solo lectura ni publicadas) de las que
    el repo `consumer` es consumidor: (nombre, carpeta de su codigo)."""
    off = set(prof.get("readonly", [])) | set(prof.get("published_libs", []))
    kinds = {r["name"]: r.get("kind", "python") for r in repos()}
    out = []
    for lib in CONFIG.get("libraries", []):
        n = lib["name"]
        if (consumer not in lib.get("consumers", []) or n not in prof.get("repos", {})
                or n in off or kinds.get(n) != "python"):
            continue
        d = wt_dir_for(prof_name, n) if prof.get("worktree") else repo_path(n)
        if d.is_dir():
            out.append((n, d))
    return out


def dist_name(name: str, d: Path) -> str:
    """Nombre del paquete de una libreria (el de su pyproject.toml; si no, el del repo)."""
    try:
        return tomllib.loads((d / "pyproject.toml").read_text())["project"]["name"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return name


def readonly_ref(p: Path, name: str, branch: str) -> str:
    """Ref que sigue un worktree de solo lectura: origin/<rama> o, si no esta en
    origin, la rama local. Solo lectura no crea ramas."""
    for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
        if _ref_exists(p, ref):
            return ref
    raise HTTPException(400, f"{name}: no existe la rama {branch} (en solo lectura no se crean ramas)")


def head_in_branches(d: Path) -> bool:
    """El HEAD (detached) esta en alguna rama local o de origin: moverlo, aunque
    sea a otra rama (p. ej. al cambiar la de un entorno), no pierde commits."""
    return bool(git(d, "for-each-ref", "--contains", "HEAD", "--count=1", "--format=%(refname)",
                    "refs/heads", "refs/remotes").strip())


def wt_ensure_readonly(name: str, branch: str, profile: str, fetch: bool = True) -> str | None:
    """Deja el worktree del repo para el perfil en HEAD detached en lo ultimo de
    `branch` (lo crea si no existe). Git impide tener la misma rama abierta en
    dos sitios, pero no el mismo commit: asi varios espacios pueden usar, p. ej.,
    desa a la vez. Si hay cambios sin commitear o commits que no estan en la
    rama no lo mueve (no se pierde nada) y devuelve el aviso. fetch=False: origin
    ya se trajo antes (p. ej. al actualizar todos los entornos de una vez)."""
    p = repo_path(name)
    d = wt_dir_for(profile, name)
    if fetch:
        git(p, "fetch", "--prune", "--quiet", timeout=120, cancellable=True)
    target = git(p, "rev-parse", readonly_ref(p, name, branch)).strip()
    if d.exists():
        on_branch = git(d, "branch", "--show-current").strip()
        head = git(d, "rev-parse", "HEAD").strip()
        if not on_branch and head == target:
            pass
        elif git(d, "status", "--porcelain").strip():
            return f"{name}: worktree con cambios locales; no se actualiza a {branch}"
        elif not on_branch and not head_in_branches(d):
            return f"{name}: el worktree tiene commits que no estan en ninguna rama; no se actualiza a {branch}"
        else:
            git(d, "checkout", "-q", "--detach", target)
    else:
        git(p, "worktree", "prune")
        git(p, "worktree", "add", "-q", "--detach", str(d), target, timeout=300)
    wt_link_github(name, d)
    wt_copy_ignored(name, d)
    return None


def wt_ensure(name: str, branch: str, profile: str, base: str | None = None) -> str | None:
    """Deja el worktree del repo para el perfil en `branch` (lo crea si no existe).
    Si la rama ya esta abierta en otro working tree falla: git no permite la
    misma rama en dos sitios y forzarlo (--force) acaba en lios. Al abrir una
    rama local que ya existia se pone al dia con origin si se puede; si no,
    devuelve el aviso. Una rama ya abierta en el worktree no se toca."""
    p = repo_path(name)
    d = wt_dir_for(profile, name)
    git(p, "fetch", "--prune", "--quiet", timeout=120, cancellable=True)
    warn = None
    if d.exists():
        cur = git(d, "branch", "--show-current").strip()
        if cur != branch:
            if git(d, "status", "--porcelain").strip():
                raise HTTPException(409, f"{name}: el worktree (worktrees/{d.name}) tiene cambios sin "
                                         f"commitear; haz commit o stash antes de pasar a {branch}")
            other = branch_open_at(p, branch, exclude=d)
            if other:
                raise HTTPException(409, branch_busy(name, branch, other))
            opts, start, warn = branch_start(p, name, branch, base)
            git(d, "checkout", "-q", *opts, start)
            if opts:
                note_branch(profile, name, branch, new=opts[0] == "--no-track")
    else:
        git(p, "worktree", "prune")
        other = branch_open_at(p, branch)
        if other:
            raise HTTPException(409, branch_busy(name, branch, other))
        opts, start, warn = branch_start(p, name, branch, base)
        git(p, "worktree", "add", "-q", *opts, str(d), start, timeout=300)
        if opts:
            note_branch(profile, name, branch, new=opts[0] == "--no-track")
    wt_link_github(name, d)
    wt_copy_ignored(name, d)
    return warn


@app.post("/api/checkout")
def api_checkout(req: CheckoutReq):
    results = []
    for item in req.items:
        try:
            warn = do_checkout(item.repo, item.branch, item.base)
            results.append({"repo": item.repo, "ok": True, "branch": item.branch, **({"warn": warn} if warn else {})})
        except (HTTPException, RuntimeError) as e:
            results.append({"repo": item.repo, "ok": False,
                            "error": str(e.detail) if isinstance(e, HTTPException) else str(e)})
    libs = {l["name"]: l.get("consumers", []) for l in CONFIG.get("libraries", [])}
    for item in req.items:
        if item.repo in libs and any(r["repo"] == item.repo and r["ok"] for r in results):
            targets = [item.repo, *libs[item.repo]]
            threading.Thread(target=uv_sync_many, args=(targets,), daemon=True).start()
    return results


def uv_sync_many(targets: list[str]) -> None:
    for name in targets:
        try:
            p = repo_path(name)
            subprocess.run(["uv", "sync"], cwd=p, capture_output=True, text=True, timeout=600,
                           stdin=subprocess.DEVNULL)
            # puede haber deshecho una libreria del espacio instalada editable:
            # que el proximo arranque lo vuelva a mirar
            deps_stamp_file(name, p).unlink(missing_ok=True)
        except Exception:
            pass


def _svc_ctx(name: str):
    """Servicio, perfil, puerto, directorio de trabajo y worktree (None si el
    servicio corre desde el repo original: su repo no esta en el perfil)."""
    svc = service(name.split("/")[-1])
    prof, _ = _split_svc_id(name)
    p = repo_path(svc["repo"])
    wt_dir = wt_dir_for(prof, svc["repo"]) if prof else None
    if wt_dir is not None and wt_dir.is_dir():
        p = wt_dir
    else:
        wt_dir = None
    return svc, prof, svc["port"], p, wt_dir


@app.post("/api/services/{name}/up")
def api_up(name: str, force: bool = False, debug: bool = False):
    """debug: con debugpy escuchando en su puerto de depuracion (solo python)."""
    svc, prof, port, p, wt_dir = _svc_ctx(name)
    ddir = None
    if debug:
        cmd = service_cmd(svc, port, p)
        if py_index(cmd) is None:
            raise HTTPException(400, f"{svc['name']}: solo se depuran servicios que arrancan con "
                                     "python (p. ej. ./.venv/bin/python -m uvicorn ...)")
        ddir = debugpy_dir(cmd, py_index(cmd), p)
    if wt_dir is not None and deps_missing(svc["repo"], wt_dir):
        return {"ok": False, "error": "deps",
                "msg": f"{svc['repo']}: el worktree no tiene instaladas sus dependencias; "
                       "se instalan al arrancar el espacio"}
    state = load_state()
    entry = state["services"].get(name)
    if entry and pid_alive(entry["pid"]) and not force:
        return {"ok": True, "msg": "ya estaba corriendo", "pid": entry["pid"]}
    others = running_of_other_space(state, prof)
    if others:
        if not force:
            raise HTTPException(409, "un solo espacio de trabajo a la vez: "
                                f"corren servicios de otro espacio ({', '.join(others)}). "
                                "Bájalos antes (o usa force=true para cambiar de espacio)")
        with state_tx() as st:
            gone = [st["services"].pop(oid, None) for oid in others]
        for oentry in gone:
            if oentry:
                kill_process(oentry["pid"])
    killed = []
    port_pids_now = port_pids(port)
    if port_pids_now:
        blockers = []
        for pid in port_pids_now:
            cmd = ps_command(pid)
            if is_dev_proc(pid):
                kill_process(pid)
                killed.append((pid, cmd[:60]))
            elif not force:
                blockers.append((pid, cmd[:60]))
        if blockers:
            return {"ok": False, "error": "port_conflict",
                    "msg": f"puerto {port} ocupado por proceso no dev: "
                           f"{[(x, c) for x, c in blockers]}"}
        if not wait_port_free(port):
            return {"ok": False, "error": "port_conflict",
                    "msg": f"el puerto {port} sigue ocupado tras matar {killed}"}
    # sin listener pero con sockets zombi (p. ej. CLOSED de un uvicorn --reload
    # anterior): no responde a connect, pero bloquea el bind con Errno 48
    zombis = [p for p in port_server_pids(port) if is_dev_proc(p)]
    for pid in zombis:
        kill_process(pid)
    if zombis and not wait_port_free(port):
        return {"ok": False, "error": "port_conflict",
                "msg": f"el puerto {port} sigue bloqueado por pids {zombis} tras matarlos"}
    if debug and port_open(debug_port_of(svc)) and not wait_port_free(debug_port_of(svc), 5):
        dp = debug_port_of(svc)
        return {"ok": False, "error": "port_conflict",
                "msg": f"el puerto de depuracion {dp} esta ocupado por {port_pids(dp)}; "
                       "cambialo con debug_port en el [[services]] de config.toml"}
    return _start_service(svc, port, killed, name=name, wt_dir=wt_dir, path=p, debug=debug, debugpy=ddir)


def log_tail(svc_id: str, chars: int = 4000) -> str:
    f = log_file_for(svc_id)
    if not f.exists():
        return ""
    return f.read_bytes()[-chars:].decode(errors="replace")


def last_log_line(svc_id: str) -> str:
    """Ultima linea con texto del log (sin colores ANSI): suele decir por que cayo."""
    lines = [l for l in re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", log_tail(svc_id, 2000)).splitlines() if l.strip()]
    return lines[-1].strip()[:300] if lines else ""


def drop_dead(mine=lambda sid: True) -> None:
    """Olvida los servicios caidos (pid muerto) que cumplan `mine`: al arrancar o
    parar su espacio dejan de mostrarse como caidos."""
    with state_tx() as st:
        for sid in [s for s, e in st["services"].items() if mine(s) and not (e and pid_alive(e["pid"]))]:
            del st["services"][sid]


def stray_pids(repo_name: str, exclude: set[int], wt_dir: Path | None = None) -> list[int]:
    needle = str(wt_dir) if wt_dir else repo_name
    out = []
    for proc in psutil.process_iter(["cmdline"]):
        cmd = " ".join(proc.info["cmdline"] or [])
        if proc.pid in exclude or "uvicorn" not in cmd or needle not in cmd:
            continue
        out.append(proc.pid)
    return out


def service_cmd(svc: dict, port: int, p: Path) -> list[str]:
    cmd = [a.replace("{port}", str(port)) for a in svc["cmd"]]
    # ejecutable relativo al repo (./.venv/bin/python): en macOS/Linux Popen lo
    # resuelve contra cwd, en Windows contra el cwd de devws; fijarlo al repo
    if not Path(cmd[0]).is_absolute() and ("/" in cmd[0] or "\\" in cmd[0]):
        cmd[0] = str(p / cmd[0])
    return cmd


DEBUG_PORT_BASE = 5678  # el puerto de debugpy por defecto; cada servicio, el suyo
PY_EXE_RE = re.compile(r"python(\d+(\.\d+)*)?(\.exe)?", re.I)
VSCODE_EXT_DIRS = ("~/.vscode/extensions", "~/.vscode-insiders/extensions")


def py_index(cmd: list[str]) -> int | None:
    """Posicion del python en el comando ("./.venv/bin/python -m uvicorn ...",
    "uv run python ..."); None si no lanza python directamente."""
    return next((i for i, a in enumerate(cmd) if PY_EXE_RE.fullmatch(Path(a).name)), None)


def debug_port_of(svc: dict) -> int:
    """Puerto de debugpy de un servicio: `debug_port` en su [[services]] o
    DEBUG_PORT_BASE + su posicion en la config (fijo: el .code-workspace lo usa)."""
    if svc.get("debug_port"):
        return int(svc["debug_port"])
    return DEBUG_PORT_BASE + next(i for i, s in enumerate(services()) if s["name"] == svc["name"])


def vscode_debugpy() -> Path | None:
    """debugpy que trae la extension Python Debugger de VS Code (la version mas nueva)."""
    found = []
    for base in VSCODE_EXT_DIRS:
        for d in Path(base).expanduser().glob("ms-python.debugpy-*"):
            libs = d / "bundled" / "libs"
            if (libs / "debugpy").is_dir():
                found.append((tuple(int(x) for x in re.findall(r"\d+", d.name)[:3]), str(libs)))
    return Path(max(found)[1]) if found else None


def debugpy_dir(cmd: list[str], i: int, p: Path) -> Path | None:
    """Carpeta que poner en el PYTHONPATH para que el servicio tenga debugpy, o
    None si su python ya lo tiene. Nunca se instala nada en el venv."""
    if os.environ.get("DEVWS_DEBUGPY"):
        return Path(os.environ["DEVWS_DEBUGPY"]).expanduser()
    try:
        res = subprocess.run([*cmd[:i + 1], "-c", "import debugpy"], cwd=p, capture_output=True,
                             timeout=30, stdin=subprocess.DEVNULL)
        if res.returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    d = vscode_debugpy()
    if d is None:
        raise HTTPException(400, "no encuentro debugpy: instala en VS Code la extension "
                                 "Python Debugger (ms-python.debugpy) o añade debugpy al venv del servicio")
    return d


def debug_cmd(cmd: list[str], i: int, dport: int) -> tuple[list[str], bool]:
    """El comando con debugpy delante del programa y sin --reload (el recargador
    lanza el servidor en otro proceso: los puntos de ruptura no llegarian)."""
    out, skip, dropped = [], False, False
    for a in cmd[i + 1:]:
        if skip:
            skip = False
            continue
        if a.startswith("--reload"):
            dropped = True
            skip = a != "--reload" and "=" not in a  # --reload-dir X
            continue
        out.append(a)
    return [*cmd[:i + 1], "-m", "debugpy", "--listen", f"127.0.0.1:{dport}", *out], dropped


def debug_attach(svc: dict) -> dict:
    """Configuracion de VS Code para engancharse al servicio en depuracion."""
    return {"name": f"devws: {svc['name']}", "type": "debugpy", "request": "attach",
            "connect": {"host": "127.0.0.1", "port": debug_port_of(svc)}}


def _start_service(svc: dict, port: int, killed: list,
                   name: str | None = None, wt_dir: Path | None = None,
                   path: Path | None = None, debug: bool = False,
                   debugpy: Path | None = None) -> dict:
    """debug: arranca con debugpy (debugpy: carpeta suya a poner en el PYTHONPATH)."""
    name = name or svc["name"]
    p = path or repo_path(svc["repo"])
    (LOGS_DIR).mkdir(exist_ok=True)
    env = os.environ.copy()
    # .env esta en .gitignore: el worktree no lo tiene; usar el del repo original
    dotenv_p = repo_path(svc["repo"]) if wt_dir is not None else p
    for k, v in load_dotenv(dotenv_p).items():
        env.setdefault(k, v)
    copied = wt_copy_env_paths(dotenv_p, p) if wt_dir is not None else []
    # las del espacio mandan sobre el .env y sobre el entorno de devws
    overrides = space_env(name)
    env.update(overrides)
    libs = local_libs(name)
    if libs:
        # el codigo local de la libreria por delante de la version instalada en el venv
        env["PYTHONPATH"] = os.pathsep.join([*(str(d) for _, d in libs),
                                             *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])])
    exclude = {os.getpid()}
    logf_path = log_file_for(name)
    cmd = service_cmd(svc, port, p)
    dport, debug_note = None, ""
    if debug:
        i = py_index(cmd)
        dport = debug_port_of(svc)
        if debugpy is not None:
            env["PYTHONPATH"] = os.pathsep.join([str(debugpy), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])])
        cmd, no_reload = debug_cmd(cmd, i, dport)
        debug_note = (f"devws: depuracion: debugpy escucha en 127.0.0.1:{dport}"
                      f"{' (sin --reload)' if no_reload else ''}; en VS Code, Ejecutar y depurar → "
                      f"\"devws: {svc['name']}\" (o una configuracion attach a ese puerto)\n")
    for attempt in (1, 2):
        if attempt == 1:
            with open(logf_path, "wb") as f:
                f.write(f"=== up {name} {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
                if copied:
                    f.write(f"devws: copiado del repo original (lo nombra su .env y git lo ignora): "
                            f"{', '.join(copied)}\n".encode())
                if overrides:
                    f.write(f"devws: variables del espacio (pisan las del .env): "
                            f"{', '.join(overrides)}\n".encode())
                f.write(debug_note.encode())
        with open(logf_path, "ab") as logf:
            proc = subprocess.Popen(
                cmd, cwd=p, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True, env=env,
            )
        try:
            branch = git(p, "branch", "--show-current", timeout=10).strip()
        except Exception:
            branch = ""
        entry = {"pid": proc.pid, "port": port,
                 "started_at": time.strftime("%H:%M:%S"),
                 "branch": branch}
        if wt_dir is not None:
            entry["wt"] = wt_dir.name
        if libs:
            entry["libs"] = [n for n, _ in libs]
        if overrides:
            entry["env"] = overrides
        if dport:
            entry["debug_port"] = dport
        with state_tx() as st:
            st["services"][name] = entry
        if wait_port(port, timeout=90, proc=proc):
            extra = f" (matado {len(killed)} proceso(s) previo(s))" if killed else ""
            out = {"ok": True, "msg": f"up en :{port}{extra}", "pid": proc.pid}
            if dport:
                out["msg"] += f"; depuracion en :{dport}"
                out["debug_port"] = dport
            return out
        if cancel_requested():
            raise JobCancelled()  # el proceso queda en state: el "parar" que sigue lo mata
        tail = log_tail(name)
        exclude.add(proc.pid)
        if attempt == 1 and any(m in tail for m in ADDR_IN_USE):
            strays = stray_pids(svc["repo"], exclude, wt_dir)
            for pid in strays:
                kill_process(pid)
            time.sleep(1)
            continue
        if proc.poll() is not None:
            return {"ok": True, "warn": f"el proceso termino (codigo {proc.returncode}) sin abrir "
                    f"el puerto {port}; revisa el log"}
        return {"ok": True, "warn": f"proceso lanzado (pid {proc.pid}) pero el puerto {port} "
                "no respondio a tiempo; revisa el log"}
    return {"ok": True, "warn": f"el puerto {port} sigue sin responder; revisa el log"}


@app.post("/api/services/{name}/down")
def api_down(name: str):
    service(name.split("/")[-1])
    with state_tx() as st:
        entry = st["services"].pop(name, None)
    if not entry:
        return {"ok": True, "msg": "no estaba gestionado por devws"}
    kill_process(entry["pid"])
    with state_tx() as st:
        remaining = any(e and pid_alive(e["pid"]) for e in st["services"].values())
        if not remaining and st.get("active_profile"):
            st["active_profile"] = None
    return {"ok": True, "msg": "down"}


def service_status(name: str, svc: dict, state: dict, conns: list | None = None) -> dict:
    entry = state["services"].get(name)
    prof, _ = _split_svc_id(name)
    port = svc["port"]
    _, _, _, p, wt_dir = _svc_ctx(name)
    pids = port_pids(port, conns)
    alive = bool(entry) and pid_alive(entry["pid"])
    owner = None
    if alive and pids:
        status = "up"
    elif alive:
        status = "starting"
    elif entry:
        status = "crashed"  # lo arranco devws y su proceso ya no vive (nadie lo paro)
    elif pids:
        # el puerto lo tiene otro servicio de devws (de otro espacio) o algo de fuera
        owner = next((sid for sid, e in state["services"].items()
                      if sid != name and e and e.get("port") == port and pid_alive(e["pid"])), None)
        status = "other_space" if owner else "external"
    else:
        status = "down"
    out = {"id": name, "name": svc["name"], "repo": svc["repo"], "port": port,
           "status": status, "pid": entry["pid"] if entry else None,
           "branch": entry.get("branch") if entry else None,
           "port_pids": pids}
    if owner:
        out["owner"] = owner.partition("/")[0] if "/" in owner else state.get("active_profile")
    if status == "crashed":
        out["last_line"] = last_log_line(name)
    if py_index(svc["cmd"]) is not None:  # se puede depurar: su puerto de debugpy
        out["debug_port"] = debug_port_of(svc)
        if alive and entry.get("debug_port"):
            out["debugging"] = True
    if prof:
        out["wt"] = True
        out["profile"] = prof
        out["from_original"] = wt_dir is None
    # librerias que usa en local: las que tenia al arrancar si corre (libs_stale:
    # el espacio ya pide otras, hay que reiniciarlo); si no, las que tendra
    want = [n for n, _ in local_libs(name, state)]
    if alive:
        out["local_libs"] = entry.get("libs", [])
        if out["local_libs"] != want:
            out["libs_stale"] = want
    else:
        out["local_libs"] = want
    # variables del espacio: env_stale si corre con otras (hay que reiniciarlo)
    want_env = space_env(name, state)
    out["env"] = sorted(want_env)
    if alive and entry.get("env", {}) != want_env:
        out["env_stale"] = True
    try:
        out["repo_branch"] = git(p, "branch", "--show-current", timeout=5).strip() or None
    except Exception:
        out["repo_branch"] = None
    return out


def service_ids(state: dict, wts: dict) -> list[str]:
    """Servicios base + los de cada perfil worktree (solo los del perfil) + los
    que sigan corriendo aunque ya no esten en su perfil (para poder bajarlos)."""
    ids = [s["name"] for s in services()]
    for prof, w in wts.items():
        ids += [f"{prof}/{s}" for s in w["services"]]
    known = {s["name"] for s in services()}
    ids += [i for i in state["services"] if i not in ids and i.split("/")[-1] in known]
    return ids


def env_profiles() -> dict[str, dict]:
    """Entornos fijos: perfiles con env_branch."""
    out = {}
    for name in api_profiles_list():
        try:
            prof = load_profile(name) or {}
        except tomllib.TOMLDecodeError:
            continue
        if prof.get("env_branch"):
            out[name] = prof
    return out


def env_status(name: str, prof: dict) -> dict:
    """Como esta cada repo de un entorno respecto a origin/<rama>, con lo que se
    sabe de origin (sin fetch: eso se hace al levantarlo o con "Comprobar con
    origin"). Por repo: behind = commits de origin que el worktree aun no tiene
    (None si el worktree aun no existe), missing = la rama no esta en origin."""
    out, fetched = {}, []
    for r, b in prof.get("repos", {}).items():
        e = {"branch": b, "behind": None, "missing": False}
        try:
            p = repo_path(r)
            fetched.append(fetched_at(p) or 0)
            ref, d = f"refs/remotes/origin/{b}", wt_dir_for(name, r)
            if not _ref_exists(p, ref):
                e["missing"] = True
            elif d.is_dir():
                e["behind"] = rev_count(d, f"HEAD..{ref}")
                e["dirty"] = wt_dirty(d)
        except (RuntimeError, HTTPException) as ex:
            e["error"] = str(ex.detail if isinstance(ex, HTTPException) else ex)
        out[r] = e
    return {"branch": prof.get("env_branch"), "repos": out,
            "fetched_at": (min(fetched) or None) if fetched else None}


@app.get("/api/state")
def api_state():
    state = load_state()
    wts = wt_profiles()
    for prof, w in wts.items():
        w["pending"] = wt_pending(prof)
        w["sync"] = sync_status(prof, load_profile(prof) or {})
    conns = tcp_conns()
    return {"services": [service_status(i, service(i.split("/")[-1]), state, conns)
                         for i in service_ids(state, wts)],
            "active_profile": state.get("active_profile"),
            "worktrees": wts,
            "environments": {n: env_status(n, p) for n, p in env_profiles().items()},
            "jobs": state.get("jobs", {})}


@app.get("/api/logs/tail")
def api_logs_tail(lines: int = 200):
    ids = service_ids(load_state(), wt_profiles())
    events = []
    for i in ids:
        f = log_file_for(i)
        if not f.exists():
            continue
        content = f.read_bytes().decode(errors="replace").splitlines()
        events.extend({"svc": i, "line": l} for l in content[-lines:])
    return events


LOG_READ_MAX = 2 * 1024 * 1024  # bytes que se leen como mucho de un log por peticion
LOG_LINE_MAX = 4000  # caracteres de la linea a medio escribir y de lo que se escribe


def read_log(f: Path, lines: int, offset: int | None = None, gen: str | None = None) -> dict:
    """Cola del log, o solo las lineas completas nuevas desde `offset` si `gen`
    (la primera linea del log) sigue siendo la misma. Si el log se ha reescrito
    (servicio rearrancado), el offset no cuadra o hay demasiado nuevo, devuelve
    la cola con reset=True. `offset` apunta al final de la ultima linea completa;
    `partial` es la linea a medio escribir."""
    if not f.exists():
        return {"lines": [], "offset": 0, "gen": "", "partial": "", "reset": bool(offset)}
    with open(f, "rb") as fh:
        first = fh.readline(LOG_LINE_MAX).decode(errors="replace").rstrip("\r\n")
        size = fh.seek(0, os.SEEK_END)
        reset = offset is not None and (gen != first or offset < 0 or offset > size
                                        or size - offset > LOG_READ_MAX)
        tail = offset is None or reset
        start = max(0, size - LOG_READ_MAX) if tail else offset
        fh.seek(start)
        data = fh.read(size - start)
    cut = data.rfind(b"\n") + 1
    out = data[:cut].decode(errors="replace").splitlines()
    if tail:
        if start > 0 and out:
            out = out[1:]  # la primera puede estar cortada por la mitad
        out = out[-lines:] if lines > 0 else []
    return {"lines": out, "offset": start + cut, "gen": first,
            "partial": data[cut:].decode(errors="replace")[-LOG_LINE_MAX:], "reset": reset}


@app.get("/api/logs/{name}")
def api_logs(name: str, lines: int = 150, offset: int | None = None, gen: str | None = None):
    return read_log(log_file_for(name), lines, offset, gen)


class LogWrite(BaseModel):
    text: str


@app.post("/api/logs/{name}/write")
def api_logs_write(name: str, body: LogWrite):
    """Escribe una linea en el log (lo que se teclea en la terminal de la UI)."""
    if len(body.text) > LOG_LINE_MAX:
        raise HTTPException(400, f"texto demasiado largo (maximo {LOG_LINE_MAX} caracteres)")
    f = log_file_for(name)
    if not f.exists():
        raise HTTPException(404, f"no hay log de {name}")
    with open(f, "ab") as fh:
        fh.write((body.text + "\n").encode())
    return {"ok": True}


@app.get("/api/profiles")
def api_profiles_list():
    if not PROFILES_DIR.exists():
        return []
    return sorted(p.stem for p in PROFILES_DIR.glob("*.toml"))


@app.get("/api/profiles/{name}")
def api_profile_get(name: str):
    prof = load_profile(name)
    if prof is None:
        raise HTTPException(404, f"perfil no existe: {name}")
    return prof


def profile_file(name: str) -> Path:
    return PROFILES_DIR / f"{name}.toml"


def load_profile(name: str) -> dict | None:
    f = profile_file(name)
    if not f.exists():
        return None
    return tomllib.loads(f.read_text())


def profile_services(prof: dict) -> list[str]:
    """Servicios del perfil en su orden de arranque (lista vacia = todos)."""
    known = [s["name"] for s in services()]
    wanted = prof.get("services", {}).get("services") or known
    return [s for s in wanted if s in known]


def profile_body(req: ProfileIn, created_at: str | None = None) -> str:
    body = [
        f'name = {toml_str(req.name)}',
        f'created_at = {toml_str(created_at or time.strftime("%Y-%m-%d %H:%M"))}',
        f'worktree = {"true" if req.worktree else "false"}',
    ]
    if req.env_branch:
        body.append(f'env_branch = {toml_str(req.env_branch)}')
    readonly = [r for r in req.readonly if r in req.repos]
    if readonly:
        body.append("readonly = [" + ", ".join(toml_str(r) for r in readonly) + "]")
    published = [r for r in dict.fromkeys(req.published_libs) if r in req.repos]
    if published:
        body.append("published_libs = [" + ", ".join(toml_str(r) for r in published) + "]")
    body += ["", "[repos]"]
    body += [f'{toml_str(r)} = {toml_str(b)}' for r, b in req.repos.items()]
    bases = {r: b for r, b in req.bases.items() if r in req.repos and r not in readonly and b}
    if bases:
        body += ["", "[bases]"] + [f'{toml_str(r)} = {toml_str(b)}' for r, b in bases.items()]
    body += ["", "[services]", "services = [" + ", ".join(toml_str(s) for s in req.services) + "]"]
    if req.env:
        body += ["", "[env]"] + [f'{toml_str(k)} = {toml_str(v)}' for k, v in req.env.items()]
    for s, vs in req.service_env.items():
        if vs:
            body += ["", f"[service_env.{toml_str(s)}]"] + [f'{toml_str(k)} = {toml_str(v)}' for k, v in vs.items()]
    return "\n".join(body) + "\n"


def profile_in(name: str, prof: dict) -> ProfileIn:
    return ProfileIn(name=name, repos=prof.get("repos", {}), worktree=bool(prof.get("worktree")),
                     services=prof.get("services", {}).get("services", []),
                     bases=prof.get("bases", {}), readonly=prof.get("readonly", []),
                     env_branch=prof.get("env_branch"), published_libs=prof.get("published_libs", []),
                     env=prof.get("env", {}), service_env=prof.get("service_env", {}))


BRANCH_RE = r"[A-Za-z0-9._/-]+"


def check_branch(b: str) -> str:
    b = (b or "").strip()
    if not re.fullmatch(BRANCH_RE, b) or ".." in b or b.startswith(("-", "/")) or b.endswith((".", "/")):
        raise HTTPException(400, f"rama invalida: {b!r}")
    return b


def check_profile(req: ProfileIn) -> None:
    check_name(req.name, "perfil")
    if req.env_branch is not None:
        normalize_env(req)
    if req.readonly and not req.worktree:
        raise HTTPException(400, "solo lectura solo se puede usar en espacios worktree")
    check_space_env(req)


ENV_VAR_RE = r"[A-Za-z_][A-Za-z0-9_]*"


def check_space_env(req: ProfileIn | SpaceEnv) -> None:
    """Variables del espacio: nombres validos, servicios que existen; quita los
    servicios sin variables."""
    known = {s["name"] for s in services()}
    unknown = [s for s in req.service_env if s not in known]
    if unknown:
        raise HTTPException(400, f"servicio desconocido en las variables: {', '.join(unknown)}")
    for vs in [req.env, *req.service_env.values()]:
        for k, v in vs.items():
            if not re.fullmatch(ENV_VAR_RE, k):
                raise HTTPException(400, f"nombre de variable invalido: {k!r} (letras, numeros y _, sin empezar por numero)")
            if "\0" in v:
                raise HTTPException(400, f"{k}: el valor no puede llevar el caracter NUL")
    req.service_env = {s: vs for s, vs in req.service_env.items() if vs}


def normalize_env(req: ProfileIn) -> None:
    """Un entorno fijo: worktrees en solo lectura (HEAD detached en lo ultimo de
    origin/<rama>) de los repos de sus servicios (por defecto, todos) mas los
    repos que se le pongan aparte, cada uno en la rama del entorno salvo
    excepcion. No crea ramas ni toca las carpetas originales."""
    branch = check_branch(req.env_branch)
    known = [s["name"] for s in services()]
    unknown = [s for s in req.services if s not in known]
    if unknown:
        raise HTTPException(400, f"servicio desconocido: {', '.join(unknown)}")
    svcs = list(dict.fromkeys(req.services)) or known  # en el orden pedido: el de arranque
    out = {}
    for s in svcs:
        r = service(s)["repo"]
        out[r] = req.repos.get(r) or branch
    for r, b in req.repos.items():
        out.setdefault(r, b or branch)
    for r in out:
        repo_path(r)
        out[r] = check_branch(out[r])
    req.env_branch, req.repos, req.worktree = branch, out, True
    req.readonly, req.bases, req.services = list(out), {}, svcs


@app.post("/api/profiles")
def api_profiles_save(req: ProfileIn):
    check_profile(req)
    PROFILES_DIR.mkdir(exist_ok=True)
    f = profile_file(req.name)
    if f.exists():
        raise HTTPException(409, f"el perfil {req.name} ya existe; usa PUT para actualizarlo")
    f.write_text(profile_body(req))
    note_used(req.name)
    return {"ok": True}


@app.put("/api/profiles")
def api_profiles_update(req: ProfileIn):
    check_profile(req)
    old = load_profile(req.name)
    if old is None:
        raise HTTPException(404, f"perfil no existe: {req.name}")
    if bool(old.get("env_branch")) != bool(req.env_branch):
        raise HTTPException(409, f"{req.name} es un {'entorno' if old.get('env_branch') else 'espacio'}"
                                 f", no un {'espacio' if old.get('env_branch') else 'entorno'}")
    profile_file(req.name).write_text(profile_body(req, old.get("created_at")))
    note_used(req.name)
    return {"ok": True}


@app.put("/api/profiles/{name}/env")
def api_profile_env(name: str, req: SpaceEnv):
    """Cambia solo las variables de entorno de un espacio o entorno (tambien
    arrancado: se aplican al reiniciar sus servicios; env_stale lo avisa)."""
    old = load_profile(check_name(name, "perfil"))
    if old is None:
        raise HTTPException(404, f"perfil no existe: {name}")
    check_space_env(req)
    pin = profile_in(name, old)
    pin.env, pin.service_env = req.env, req.service_env
    profile_file(name).write_text(profile_body(pin, old.get("created_at")))
    return {"ok": True}


@app.delete("/api/profiles/{name}")
def api_profiles_delete(name: str):
    f = profile_file(check_name(name, "perfil"))
    if f.exists():
        f.unlink()
    orphans_left = WT_DIR.exists() and any(WT_DIR.glob(f"{name}__*"))
    with state_tx() as st:
        if st.get("active_profile") == name:
            st["active_profile"] = None
        st.get("jobs", {}).pop(name, None)
        st.get("used", {}).pop(name, None)
        if not orphans_left:  # sin carpetas suyas, sus ramas apuntadas ya no son de nadie
            st.get("branches", {}).pop(name, None)
    return {"ok": True}


# --- espacios de trabajo: arrancar / parar perfiles --------------------------
# Un perfil es un espacio de trabajo: in-place (checkout en los repos originales)
# o worktree (worktrees/{perfil}__{repo}; los repos no incluidos corren desde el
# original). Solo uno arrancado a la vez. Arrancar y parar son trabajos en
# segundo plano: progreso en state["jobs"][perfil] = {action, status, step, error}
# y salida en logs/{perfil}--actividad.log. De los worktrees, la fuente de verdad
# es el perfil (profiles/*.toml) + lo que hay en disco.


def wt_profiles() -> dict[str, dict]:
    """Perfiles worktree con algun worktree en disco."""
    out = {}
    if not PROFILES_DIR.exists():
        return out
    for f in sorted(PROFILES_DIR.glob("*.toml")):
        try:
            prof = tomllib.loads(f.read_text())
        except tomllib.TOMLDecodeError:
            continue
        if not prof.get("worktree"):
            continue
        on_disk = {r: b for r, b in prof.get("repos", {}).items() if wt_dir_for(f.stem, r).is_dir()}
        if on_disk:
            out[f.stem] = {"repos": on_disk, "services": profile_services(prof),
                           "readonly": [r for r in prof.get("readonly", []) if r in on_disk]}
    return out


def wt_pending(profile: str) -> list[str]:
    """Repos del perfil cuyo worktree falta, esta en otra rama o, en solo lectura,
    no esta en lo ultimo de su rama (se aplica al arrancar)."""
    out = []
    prof = load_profile(profile) or {}
    readonly = set(prof.get("readonly", []))
    for r, b in prof.get("repos", {}).items():
        d = wt_dir_for(profile, r)
        try:
            if not d.is_dir():
                out.append(r)
            elif r in readonly:
                target = git(repo_path(r), "rev-parse", readonly_ref(repo_path(r), r, b), timeout=5).strip()
                if (git(d, "branch", "--show-current", timeout=5).strip()
                        or git(d, "rev-parse", "HEAD", timeout=5).strip() != target):
                    out.append(r)
            elif git(d, "branch", "--show-current", timeout=5).strip() != b:
                out.append(r)
        except Exception:
            out.append(r)
    return out


def wt_changes(d: Path) -> list[str]:
    """Rutas con cambios sin commitear (incluye no versionados no ignorados)."""
    paths, skip = [], False
    for e in git(d, "status", "--porcelain", "-z").split("\0"):
        if skip or not e:
            skip = False
            continue
        paths.append(e[3:])
        skip = e[0] in "RC"  # renombrado o copiado: le sigue la ruta de origen
    return paths


def wt_dirty(d: Path) -> int:
    """Ficheros con cambios sin commitear (incluye no versionados no ignorados)."""
    try:
        return len(wt_changes(d))
    except RuntimeError:
        return 0


def space_ids(profile: str, prof: dict, state: dict) -> list[str]:
    """Ids de servicio corriendo que pertenecen al espacio del perfil."""
    alive = [sid for sid, e in state["services"].items() if e and pid_alive(e["pid"])]
    if prof.get("worktree"):
        return [sid for sid in alive if sid.startswith(f"{profile}/")]
    if state.get("active_profile") == profile:
        return [sid for sid in alive if "/" not in sid]
    return []


def job_log(profile: str) -> Path:
    return log_file_for(f"{profile}--actividad")


def _set_job(profile: str, **info) -> None:
    with state_tx() as st:
        st.setdefault("jobs", {})[profile] = info


class Job:
    """Contexto de un trabajo: anota pasos en state y en el log de actividad."""

    def __init__(self, profile: str, action: str, append: bool = False):
        self.profile, self.action = profile, action
        LOGS_DIR.mkdir(exist_ok=True)
        self.log = job_log(profile)
        with open(self.log, "a" if append else "w") as fh:
            fh.write(f"=== {action} {profile} {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")

    def step(self, msg: str) -> None:
        if cancel_requested():
            raise JobCancelled()
        _set_job(self.profile, action=self.action, status="running", step=msg)
        with open(self.log, "a") as fh:
            fh.write(f"\n--- {time.strftime('%H:%M:%S')} {msg}\n")

    def run(self, cmd: list[str], cwd: Path, timeout: int) -> int:
        with open(self.log, "ab") as fh:
            proc = subprocess.Popen([shutil.which(cmd[0]) or cmd[0], *cmd[1:]], cwd=cwd,
                                    stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT)
            return run_cancellable(proc, timeout)[0]


def install_libs(job: Job, rname: str) -> list[tuple[str, Path]]:
    """Librerias del espacio que el repo instala desde su codigo local en vez de
    pedirlas al indice: las de space_libs, si se instala con el uv sync de siempre."""
    r = next((r for r in repos() if r["name"] == rname), {})
    prof = load_profile(job.profile)
    if prof is None or install_cmd(r) != DEFAULT_INSTALL["python"]:
        return []
    return space_libs(job.profile, prof, rname)


def deps_install(job: Job, rname: str, d: Path, libs: list[tuple[str, Path]] = ()) -> None:
    r = next((r for r in repos() if r["name"] == rname), {})
    cmd = install_cmd(r)
    if not cmd:
        return
    if libs and (d / "uv.lock").is_file():
        deps_install_local_libs(job, rname, d, libs)
        return
    job.step(f"{rname}: instalando dependencias ({' '.join(cmd[:2])})")
    rc = job.run(cmd, d, 1800 if r.get("kind") == "npm" else 900)
    if rc != 0 and cmd == DEFAULT_INSTALL["python"]:
        # registry de paquetes caido: reintentar con la cache local (wheels de otros repos)
        job.step(f"{rname}: uv sync --offline")
        rc = job.run(["uv", "sync", "--offline"], d, 900)
    if rc != 0:
        raise RuntimeError(f"{rname}: fallo la instalacion de dependencias (codigo {rc})")
    # despues de instalar: uv sync / npm install pueden crear o tocar el lockfile
    WT_DIR.mkdir(exist_ok=True)
    deps_stamp_file(rname, d).write_text(deps_hash(rname, d, libs))


def deps_install_local_libs(job: Job, rname: str, d: Path, libs: list[tuple[str, Path]]) -> None:
    """Dependencias de un consumidor de librerias del espacio sin pedirlas al
    indice: lo de su uv.lock salvo esas librerias (no se re-resuelve, asi vale
    aunque pida una version aun sin publicar, y no se toca el uv.lock) y luego
    cada libreria editable desde su codigo en el espacio (con sus dependencias,
    tambien las nuevas). Al quitarla del espacio cambia el sello y un uv sync
    normal vuelve a poner la publicada."""
    names = [dist_name(n, p) for n, p in libs]
    extra = [a for n in names for a in ("--no-install-package", n)]
    job.step(f"{rname}: instalando dependencias (uv sync --frozen, sin {', '.join(names)})")
    rc = job.run(["uv", "sync", "--frozen", *extra], d, 900)
    if rc != 0:
        job.step(f"{rname}: uv sync --frozen --offline")
        rc = job.run(["uv", "sync", "--frozen", "--offline", *extra], d, 900)
    if rc != 0:
        raise RuntimeError(f"{rname}: fallo la instalacion de dependencias (codigo {rc})")
    for (n, p), dist in zip(libs, names):
        # --python: si no, uv pip usaria el venv del propio devws (VIRTUAL_ENV)
        job.step(f"{rname}: {dist} editable desde el espacio ({p.name})")
        if job.run(["uv", "pip", "install", "--python", str(d / ".venv"), "-e", str(p)], d, 900) != 0:
            job.step(f"AVISO {rname}: no se pudo instalar {dist} editable; se usa desde el espacio "
                     f"por el PYTHONPATH, pero sus dependencias nuevas no se instalan")
    WT_DIR.mkdir(exist_ok=True)
    deps_stamp_file(rname, d).write_text(deps_hash(rname, d, libs))


# ficheros que definen las dependencias: si no cambian, no se reinstala
DEPS_FILES = ("uv.lock", "pyproject.toml", "requirements.txt", "package-lock.json", "package.json")


def deps_stamp_file(rname: str, d: Path) -> Path:
    # junto al worktree, no dentro: dentro saldria como fichero sin versionar.
    # El de la carpeta original de un repo, en worktrees/ de devws (no se ensucia
    # la carpeta del usuario): <repo>.deps, que no choca con <perfil>__<repo>.deps
    if d.parent == WT_DIR:
        return d.with_name(d.name + ".deps")
    return WT_DIR / f"{rname}.deps"


def deps_hash(rname: str, d: Path, libs: list[tuple[str, Path]] = ()) -> str:
    """Huella de lo que define sus dependencias: instalador, lockfiles y las
    librerias del espacio que usa en local (cuales, donde y su pyproject.toml)."""
    r = next((r for r in repos() if r["name"] == rname), {})
    h = hashlib.sha256(json.dumps(install_cmd(r)).encode())
    for f in DEPS_FILES:
        if (d / f).is_file():
            h.update(f.encode() + b"\0" + (d / f).read_bytes())
    for n, p in libs:
        h.update(f"lib\0{n}\0{p}\0".encode())
        if (p / "pyproject.toml").is_file():
            h.update((p / "pyproject.toml").read_bytes())
    return h.hexdigest()


def deps_needed(rname: str, d: Path, libs: list[tuple[str, Path]] = ()) -> bool:
    """Faltan las dependencias o cambiaron sus ficheros desde la ultima instalacion."""
    if deps_missing(rname, d):
        return True
    r = next((r for r in repos() if r["name"] == rname), {})
    if not install_cmd(r):
        return False
    f = deps_stamp_file(rname, d)
    return not f.exists() or f.read_text().strip() != deps_hash(rname, d, libs)


def deps_missing(rname: str, d: Path) -> bool:
    r = next((r for r in repos() if r["name"] == rname), {})
    if not install_cmd(r):
        return False
    if (d / ("node_modules" if r.get("kind") == "npm" else ".venv")).exists():
        return False
    # el instalador ya corrio con estos ficheros y no creo la carpeta: el repo no
    # tiene dependencias que instalar (npm install sin dependencias no crea node_modules)
    f = deps_stamp_file(rname, d)
    return not (f.exists() and f.read_text().strip() == deps_hash(rname, d))


def job_prepare(job: Job, prof: dict, deps: bool = False) -> None:
    """Worktrees en su rama. Con deps, tambien sus dependencias, y solo si
    cambiaron los ficheros que las definen (lockfiles), no por cambiar de rama.
    Para explorar o editar no hacen falta: se instalan al arrancar."""
    bases = prof.get("bases", {})
    readonly = set(prof.get("readonly", []))
    for rname, branch in prof.get("repos", {}).items():
        d = wt_dir_for(job.profile, rname)
        if rname in readonly:
            job.step(f"{rname}: worktree de solo lectura en {branch}")
            warn = wt_ensure_readonly(rname, branch, job.profile)
            if warn:
                job.step(f"AVISO {warn}")
            continue
        job.step(f"{rname}: worktree en {branch}" if not d.is_dir() else f"{rname}: comprobando worktree")
        warn = wt_ensure(rname, branch, job.profile, bases.get(rname))
        if warn:
            job.step(f"AVISO {warn}")
    if deps:
        for rname in prof.get("repos", {}):
            d, libs = wt_dir_for(job.profile, rname), install_libs(job, rname)
            if deps_needed(rname, d, libs):
                deps_install(job, rname, d, libs)


def job_checkout(job: Job, prof: dict) -> None:
    """In-place: checkout en los repos originales (+ uv sync si cambia una libreria;
    sus consumidores, al arrancarlos: deps_originals)."""
    bases = prof.get("bases", {})
    libs = {l["name"]: l.get("consumers", []) for l in CONFIG.get("libraries", [])}
    for rname, branch in prof.get("repos", {}).items():
        before = git(repo_path(rname), "branch", "--show-current").strip()
        job.step(f"{rname}: checkout {branch}")
        warn = do_checkout(rname, branch, bases.get(rname))
        if warn:
            job.step(f"AVISO {warn}")
        if rname in libs and before != branch:
            job.step(f"{rname}: uv sync (cambio de rama)")
            job.run(["uv", "sync"], repo_path(rname), 600)


def job_start(job: Job, prof: dict, services_too: bool = True) -> list[str]:
    is_wt = bool(prof.get("worktree"))
    if services_too:
        drop_dead()  # arranque limpio: los caidos de antes (de cualquier espacio) se olvidan
        # regla de oro: un solo espacio arrancado; se para todo lo que corra
        running = [sid for sid, e in load_state()["services"].items() if e and pid_alive(e["pid"])]
        for sid in reversed(running):
            job.step(f"parando {sid} (otro espacio)")
            api_down(sid)
    if is_wt:
        job_prepare(job, prof, deps=services_too or job.action == "install")
    else:
        job_checkout(job, prof)
    if not services_too:
        return []
    errors = []
    # activo desde ya (no al acabar): si se corta a medias, parar sabe que
    # servicios son suyos (en in-place no se distinguen de los sueltos)
    with state_tx() as st:
        st["active_profile"] = job.profile
    svcs = profile_services(prof)
    errors += deps_originals(job, [f"{job.profile}/{s}" if is_wt else s for s in svcs])
    for i, s in enumerate(svcs, 1):
        job.step(f"arrancando {s} ({i}/{len(svcs)})")
        r = api_up(f"{job.profile}/{s}" if is_wt else s, force=True)
        if not r.get("ok") or r.get("warn"):
            errors.append(f"{s}: {r.get('warn') or r.get('msg')}")
    return errors


def deps_originals(job: Job, sids: list[str]) -> list[str]:
    """Dependencias de los repos cuyos servicios corren desde su carpeta original
    (no estan en el espacio, o es in-place), con el mismo criterio que los
    worktrees: solo si faltan o cambiaron sus lockfiles desde la ultima vez. Si
    falla se avisa y se arranca igual: puede que el servicio funcione."""
    errors, seen = [], set()
    for sid in sids:
        svc, _, _, p, wt_dir = _svc_ctx(sid)
        rname = svc["repo"]
        if wt_dir is not None or rname in seen:
            continue
        seen.add(rname)
        libs = install_libs(job, rname)
        if deps_needed(rname, p, libs):
            try:
                deps_install(job, rname, p, libs)
            except RuntimeError as e:
                job.step(f"AVISO {e}")
                errors.append(str(e))
    return errors


def job_stop(job: Job, prof: dict) -> None:
    state = load_state()
    ids = space_ids(job.profile, prof, state)
    order = profile_services(prof)
    ids.sort(key=lambda sid: -order.index(sid.split("/")[-1]) if sid.split("/")[-1] in order else 0)
    for sid in ids:
        job.step(f"parando {sid.split('/')[-1]}")
        api_down(sid)
    drop_dead((lambda sid: sid.startswith(f"{job.profile}/")) if prof.get("worktree") else (lambda sid: "/" not in sid))
    with state_tx() as st:
        if st.get("active_profile") == job.profile:
            st["active_profile"] = None


def run_job(profile: str, action: str, append: bool = False, arg: str | None = None) -> None:
    global _stop_after
    job = Job(profile, action, append)
    prof = load_profile(profile) or {}
    errors, cancelled = [], False
    try:
        if action == "stop":
            job_stop(job, prof)
        elif action == "fetch":
            errors = job_fetch(job)
        elif action == "update_envs":
            errors = job_update_envs(job)
        elif action == "sync":
            errors = job_sync(job, prof, arg)
        else:
            errors = job_start(job, prof, services_too=(action == "start"))
    except JobCancelled:
        cancelled = True
    except Exception as e:  # hilo en segundo plano: el error tiene que llegar a la UI
        errors.append(str(e.detail) if isinstance(e, HTTPException) else str(e))
    with open(job.log, "a") as fh:
        end = "cortado para parar" if cancelled else ("ERROR: " + "; ".join(errors) if errors else "listo")
        fh.write(f"\n=== {end} ===\n")
    with _job_lock:
        nxt, _stop_after = _stop_after, None
        _set_job(profile, action=action, status="cancelled" if cancelled else "error" if errors else "ok",
                 error="; ".join(errors) or None, finished=time.strftime("%H:%M"))
        if profile not in (FETCH_JOB, ENVS_JOB):
            note_used(profile)
        if nxt:  # se pidio parar mientras trabajaba: ahora toca parar
            _set_job(nxt, action="stop", status="running", step="parando…")
            _launch_job(nxt, "stop", append=True)


def _launch_job(profile: str, action: str, append: bool = False, arg: str | None = None) -> None:
    global _job_thread
    _job_cancel.clear()
    _job_thread = threading.Thread(target=run_job, args=(profile, action, append, arg), daemon=True)
    _job_thread.start()


def _busy_job() -> tuple[str, dict] | None:
    return next(((p, j) for p, j in load_state().get("jobs", {}).items()
                 if j.get("status") == "running"), None)


def start_job(profile: str, action: str, arg: str | None = None) -> None:
    with _job_lock:
        busy = _busy_job()
        if busy:
            raise HTTPException(409, f"espera: {job_who(busy[0])} todavia esta trabajando")
        _set_job(profile, action=action, status="running",
                 step="parando…" if action == "stop" else "empezando…")
        _launch_job(profile, action, arg=arg)


def request_stop(profile: str) -> None:
    """Parar se puede pedir siempre: si hay un trabajo en marcha (arrancar,
    preparar, instalar) se corta y, en cuanto lo nota, se para `profile`."""
    global _stop_after
    with _job_lock:
        busy = _busy_job()
        if not busy:
            return start_job(profile, "stop")
        other, job = busy
        if job.get("action") == "stop" or _stop_after:
            if (_stop_after or other) == profile:
                return  # ya se esta parando
            raise HTTPException(409, f"espera: {other} todavia se esta parando")
        _stop_after = profile
        _job_cancel.set()
        _set_job(other, action=job.get("action"), status="running", step="cortando para parar…")
        if other != profile:
            _set_job(profile, action="stop", status="running",
                     step=f"esperando a que se corte el trabajo de {other}…")


def reset_interrupted_jobs() -> None:
    """Un trabajo 'running' al arrancar el servidor murio con el anterior."""
    with state_tx() as st:
        for info in st.get("jobs", {}).values():
            if info.get("status") == "running":
                info.update(status="error", step=None,
                            error="interrumpido al reiniciar devws; vuelve a intentarlo")


def _profile_or_404(name: str) -> dict:
    prof = load_profile(name)
    if prof is None:
        raise HTTPException(404, f"perfil no existe: {name}")
    for r in prof.get("repos", {}):
        repo_path(r)
    return prof


@app.post("/api/profiles/{name}/start")
def api_profile_start(name: str, force: bool = False):
    """Arranca el espacio del perfil (prepara/checkout + servicios). Si hay otro
    espacio arrancado responde 409 salvo force=true, que lo para antes."""
    prof = _profile_or_404(name)
    state = load_state()
    mine = set(space_ids(name, prof, state))
    others = [sid for sid, e in state["services"].items()
              if e and pid_alive(e["pid"]) and sid not in mine]
    if others and not force:
        owner = state.get("active_profile") or others[0].partition("/")[0]
        # la UI reconoce el caso por el codigo, no por el texto
        raise HTTPException(409, f"está arrancado {owner}: se parará para arrancar {name}",
                            headers={"X-Devws-Code": "other_space_running"})
    start_job(name, "start")
    return {"ok": True}


@app.post("/api/profiles/{name}/stop")
def api_profile_stop(name: str):
    """Para el espacio; si hay un trabajo en marcha lo corta antes."""
    _profile_or_404(name)
    request_stop(name)
    return {"ok": True}


@app.post("/api/profiles/{name}/prepare")
def api_profile_prepare(name: str):
    """Solo los worktrees en su rama (sin dependencias ni servicios): rapido,
    basta para explorar o editar."""
    if not _profile_or_404(name).get("worktree"):
        raise HTTPException(400, f"{name} no es un perfil worktree")
    start_job(name, "prepare")
    return {"ok": True}


@app.post("/api/profiles/{name}/install")
def api_profile_install(name: str):
    """Worktrees + dependencias (las que hayan cambiado), sin arrancar servicios:
    p. ej. para pasar los tests en el worktree."""
    if not _profile_or_404(name).get("worktree"):
        raise HTTPException(400, f"{name} no es un perfil worktree")
    start_job(name, "install")
    return {"ok": True}


def own_repos(prof: dict) -> list[str]:
    """Repos de un espacio worktree con rama propia (no en solo lectura)."""
    ro = set(prof.get("readonly", []))
    return [r for r in prof.get("repos", {}) if r not in ro]


@app.post("/api/profiles/{name}/sync")
def api_profile_sync(name: str, repo: str | None = None):
    """Traer: merge en las ramas del espacio (o solo en la de `repo`) de lo nuevo
    de su destino en origin (su base o desa, develop o la rama por defecto).
    Reinicia los servicios afectados que esten corriendo."""
    prof = _profile_or_404(name)
    if not prof.get("worktree") or prof.get("env_branch"):
        raise HTTPException(400, f"{name} no es un espacio con worktrees propios")
    if repo is not None and repo not in own_repos(prof):
        raise HTTPException(400, f"{repo}: no tiene rama propia en {name}")
    if not own_repos(prof):
        raise HTTPException(400, f"{name}: no tiene repos con rama propia (todos en solo lectura)")
    start_job(name, "sync", repo)
    return {"ok": True}


@app.post("/api/profiles/{name}/sync/abort")
def api_profile_sync_abort(name: str, repo: str):
    """Aborta el merge a medias (con conflictos) del worktree de `repo`."""
    prof = _profile_or_404(name)
    d = wt_dir_for(name, repo)
    if repo not in prof.get("repos", {}) or not d.is_dir():
        raise HTTPException(404, f"{repo}: no tiene worktree en {name}")
    with _job_lock:
        busy = _busy_job()
        if busy and busy[0] == name:
            raise HTTPException(409, f"espera: {name} todavia esta trabajando")
        if not merging(d):
            raise HTTPException(409, f"{repo}: no hay ningun merge a medias")
        git(d, "merge", "--abort")
    return {"ok": True}


def detached_follows(d: Path) -> str | None:
    """Rama de origin cuyo ultimo commit es el HEAD detached del worktree."""
    for ref in git(d, "branch", "-r", "--points-at", "HEAD", "--format=%(refname:short)").split():
        if ref.startswith("origin/") and ref != "origin/HEAD":
            return ref.removeprefix("origin/")
    return None


def orphan_worktrees() -> list[dict]:
    registered = {wt_dir_for(prof, r).name for prof, w in wt_profiles().items() for r in w["repos"]}
    out = []
    if not WT_DIR.exists():
        return out
    for d in sorted(WT_DIR.iterdir()):
        if not d.is_dir() or "__" not in d.name or d.name in registered:
            continue
        # los perfiles no pueden llevar "__": el primero separa perfil y repo
        prof, _, rname = d.name.partition("__")
        try:
            branch = git(d, "branch", "--show-current").strip() or None
            follows = None if branch else detached_follows(d)
        except Exception:
            continue
        out.append({"dir": d.name, "profile": prof, "repo": rname,
                    "branch": branch, "follows": follows, "dirty": wt_dirty(d) > 0})
    return out


@app.get("/api/worktrees/orphans")
def api_wt_orphans():
    return orphan_worktrees()


@app.post("/api/worktrees/orphans/{dir}/adopt")
def api_wt_adopt(dir: str):
    if "__" not in dir or not (WT_DIR / dir).is_dir():
        raise HTTPException(404, f"worktree no existe: {dir}")
    prof, _, rname = dir.partition("__")
    check_name(prof, "perfil")
    try:
        repo_path(rname)
    except HTTPException:
        raise HTTPException(404, f"repo desconocido: {rname}")
    branch = git(WT_DIR / dir, "branch", "--show-current").strip()
    readonly = False
    if not branch:
        # detached: se adopta en solo lectura si esta en lo ultimo de una rama de origin
        branch, readonly = detached_follows(WT_DIR / dir), True
        if not branch:
            raise HTTPException(409, f"{dir}: el worktree no esta en ninguna rama (detached)")
    old = load_profile(prof)
    if old is not None and not old.get("worktree"):
        raise HTTPException(409, f"ya existe un perfil in-place llamado {prof}")
    if old is not None and old.get("env_branch"):
        raise HTTPException(409, f"{prof} es un entorno: edítalo para añadirle el repo")
    if old is None:
        # sin lista de servicios = todos (los de otros repos corren desde el original)
        req = ProfileIn(name=prof, repos={rname: branch}, worktree=True)
    else:
        # se suma al perfil worktree existente (varios repos del mismo perfil)
        req = profile_in(prof, old)
        req.repos = {**req.repos, rname: branch}
    req.readonly = [r for r in req.readonly if r != rname] + ([rname] if readonly else [])
    PROFILES_DIR.mkdir(exist_ok=True)
    profile_file(prof).write_text(profile_body(req, old.get("created_at") if old else None))
    start_job(prof, "prepare")
    return {"ok": True, "profile": prof,
            "msg": f"{rname} adoptado en el perfil {prof}; comprobando el worktree en segundo plano"}


def wt_remove_dirs(dirs: list[tuple[str, Path]], force: bool) -> list[str]:
    """git worktree remove de cada (repo, dir). Sin force, si alguno tiene cambios
    sin commitear no se borra nada (409). Las ramas y sus commits no se pierden."""
    dirty = [f"{d.name} ({n} fichero(s))" for _, d in dirs if (n := wt_dirty(d))]
    if dirty and not force:
        raise HTTPException(409, "cambios sin commitear en " + ", ".join(dirty)
                            + ": se perderian al borrar")
    errs = []
    for rname, d in dirs:
        try:
            git(repo_path(rname), "worktree", "remove", "--force", str(d), timeout=120)
            deps_stamp_file(rname, d).unlink(missing_ok=True)
        except (RuntimeError, HTTPException) as e:
            errs.append(f"{rname}: {e.detail if isinstance(e, HTTPException) else e}")
    return errs


@app.post("/api/worktrees/orphans/{dir}/remove")
def api_wt_orphan_remove(dir: str, force: bool = False):
    d = WT_DIR / dir
    if "__" not in dir or not d.is_dir():
        raise HTTPException(404, f"worktree no existe: {dir}")
    _, _, rname = dir.partition("__")
    errs = wt_remove_dirs([(rname, d)], force)
    if errs:
        raise HTTPException(500, f"no se pudo eliminar: {errs[0]}")
    return {"ok": True}


@app.post("/api/services/wt/{profile}/{name}/up")
def api_wt_up(profile: str, name: str, force: bool = False, debug: bool = False):
    return api_up(f"{profile}/{name}", force=force, debug=debug)


@app.post("/api/services/wt/{profile}/{name}/down")
def api_wt_down_svc(profile: str, name: str):
    return api_down(f"{profile}/{name}")


@app.get("/api/logs/wt/{profile}/{name}")
def api_wt_logs(profile: str, name: str, lines: int = 150,
                offset: int | None = None, gen: str | None = None):
    return api_logs(f"{profile}/{name}", lines=lines, offset=offset, gen=gen)


@app.post("/api/logs/wt/{profile}/{name}/write")
def api_wt_logs_write(profile: str, name: str, body: LogWrite):
    return api_logs_write(f"{profile}/{name}", body)


def wt_down_profile(profile: str) -> list:
    with state_tx() as st:
        gone = [(sid, st["services"].pop(sid)) for sid in list(st["services"])
                if sid.startswith(f"{profile}/")]
        if gone and st.get("active_profile") == profile:
            st["active_profile"] = None
    out = []
    for sid, entry in gone:
        if entry:
            kill_process(entry["pid"])
        out.append((sid.split("/", 1)[1], {"ok": True, "msg": "down"}))
    return out


WS_DIR = ROOT / "workspaces"


def code_workspace(name: str, dirs: list[str]) -> dict:
    """Carpetas del espacio y, para depurar, una configuracion attach por cada
    servicio python suyo (y "todos" si hay varios)."""
    svcs = [service(s) for s in profile_services(load_profile(name) or {})]
    confs = [debug_attach(s) for s in svcs if py_index(s["cmd"]) is not None]
    out = {"folders": [{"path": d} for d in dirs]}
    if confs:
        out["launch"] = {"version": "0.2.0", "configurations": confs}
        if len(confs) > 1:
            out["launch"]["compounds"] = [{"name": "devws: todos",
                                           "configurations": [c["name"] for c in confs]}]
    return out


@app.post("/api/worktrees/{name}/open")
def api_wt_open(name: str):
    w = wt_profiles().get(name)
    if not w:
        raise HTTPException(404, f"worktree no existe: {name}")
    dirs = [str(wt_dir_for(name, r)) for r in w["repos"]]
    if not dirs:
        raise HTTPException(404, f"sin directorios de worktree en disco para: {name}")
    code = shutil.which("code") or next((p for p in ("/opt/homebrew/bin/code", "/usr/local/bin/code") if Path(p).exists()), None)
    if not code:
        raise HTTPException(500, "comando 'code' no encontrado en PATH")
    ws_file = WS_DIR / f"{name}.code-workspace"
    ws_file.parent.mkdir(parents=True, exist_ok=True)
    ws_file.write_text(json.dumps(code_workspace(name, dirs), indent=2))
    subprocess.Popen([code, "--new-window", str(ws_file)], start_new_session=True,
                     stdin=subprocess.DEVNULL)
    return {"ok": True, "opened": str(ws_file), "folders": dirs}


@app.post("/api/worktrees/{name}/down")
def api_wt_down(name: str):
    if name not in wt_profiles():
        raise HTTPException(404, f"worktree no existe: {name}")
    return {"ok": True, "services": wt_down_profile(name)}


@app.delete("/api/worktrees/{name}")
def api_wt_remove(name: str, force: bool = False):
    w = wt_profiles().get(name)
    if not w:
        raise HTTPException(404, f"worktree no existe: {name}")
    if load_state().get("jobs", {}).get(name, {}).get("status") == "running":
        raise HTTPException(409, f"{name}: esta trabajando; espera a que termine")
    dirs = [(r, wt_dir_for(name, r)) for r in w["repos"]]
    if any(wt_dirty(d) for _, d in dirs) and not force:
        wt_remove_dirs(dirs, force=False)  # lanza el 409 con el detalle
    wt_down_profile(name)
    errs = wt_remove_dirs(dirs, force=True)
    return {"ok": True, "errors": errs}


# --- limpieza: que espacios sobran -----------------------------------------------
# Por espacio: cuando se uso por ultima vez y, por repo, si su rama tiene trabajo
# que solo esta en local, si ya esta en su destino (merge, squash o rebase) o si
# se borro en origin. Con eso, un veredicto: se puede borrar, revisar o en uso.
# Al eliminar un espacio se borran tambien las ramas que devws creo para el: la
# local si no se pierde nada y la de origin si la creo el espacio y ya esta
# mergeada. Nunca una rama protegida, ni la de otro espacio, ni una abierta.

STALE_DAYS = 7  # dias sin tocar un espacio para avisar
PROTECTED_BRANCHES = {"main", "master", "develop", "development", "dev", "desa", "inte", "int",
                      "pre", "preprod", "prod", "production", "staging", "release", "qa", "test", "uat"}
FETCH_JOB = "__origin"  # trabajo "Comprobar con origin": ningun perfil puede llamarse asi
ENVS_JOB = "__entornos"  # trabajo "Actualizar entornos" (tampoco es un perfil)
SIZE_TTL = 600  # segundos que vale el tamaño medido de una carpeta


def job_who(name: str) -> str:
    return {FETCH_JOB: "la comprobación con origin", ENVS_JOB: "la actualización de los entornos"}.get(name, name)


def note_branch(profile: str, repo: str, branch: str, new: bool) -> None:
    """Apunta una rama que devws ha creado para el espacio. new: creada desde
    una base (la de origin, si se sube, tambien es del espacio); si no, ya
    existia en origin y solo la copia local es del espacio."""
    with state_tx() as st:
        lst = st.setdefault("branches", {}).setdefault(profile, [])
        lst[:] = [e for e in lst if (e["repo"], e["branch"]) != (repo, branch)]
        lst.append({"repo": repo, "branch": branch, "new": new})


def note_used(profile: str) -> None:
    with state_tx() as st:
        st.setdefault("used", {})[profile] = time.time()


def job_fetch(job: Job) -> list[str]:
    """Comprobar con origin: git fetch --prune de todos los repos."""
    errors = []
    for r in repos():
        job.step(f"{r['name']}: trayendo lo nuevo de origin")
        try:
            git(repo_path(r["name"]), "fetch", "--prune", "--quiet", timeout=120, cancellable=True)
        except (RuntimeError, HTTPException) as e:
            errors.append(f"{r['name']}: {e.detail if isinstance(e, HTTPException) else e}")
    return errors


def merging(d: Path) -> bool:
    """Hay un merge a medias (con conflictos sin resolver o sin su commit)."""
    return subprocess.run(["git", "-C", str(d), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                          capture_output=True, stdin=subprocess.DEVNULL).returncode == 0


def sync_dest(p: Path, prof: dict, r: str) -> str | None:
    """Rama de la que se trae lo nuevo (y en la que se integrara): la base del
    perfil para ese repo o, si no tiene, la de integracion (desa, develop o la
    rama por defecto de origin)."""
    return prof.get("bases", {}).get(r) or integration_branch(p)


def sync_status(profile: str, prof: dict) -> dict:
    """Por repo con rama propia y worktree: dest, behind (commits de su destino
    que aun no tiene, con lo ya traido de origin: sin fetch) y merging."""
    out = {}
    for r in own_repos(prof) if prof.get("worktree") and not prof.get("env_branch") else []:
        d = wt_dir_for(profile, r)
        if not d.is_dir():
            continue
        try:
            p = repo_path(r)
            dest = sync_dest(p, prof, r)
            ref = dest_ref(p, dest)
            out[r] = {"dest": dest, "behind": rev_count(d, f"HEAD..{ref}") if ref else None,
                      "merging": merging(d)}
        except (RuntimeError, HTTPException):
            continue
    return out


def job_sync(job: Job, prof: dict, only: str | None) -> list[str]:
    """Traer: merge de lo nuevo del destino en cada rama propia del espacio (o
    solo en la de `only`). Lo que no se puede (cambios sin commitear, conflictos)
    se dice y se sigue con el resto. Luego reinicia lo afectado que corra."""
    errors, changed = [], []
    for r in [only] if only else own_repos(prof):
        try:
            if sync_repo(job, prof, r):
                changed.append(r)
        except RuntimeError as e:
            job.step(f"AVISO {e}")
            errors.append(str(e))
    if changed:
        errors += sync_restart(job, prof, changed)
    return errors


def sync_repo(job: Job, prof: dict, r: str) -> bool:
    """Merge de origin/<destino> en el worktree de `r`. True si trajo algo."""
    d, want, p = wt_dir_for(job.profile, r), prof["repos"][r], repo_path(r)
    if not d.is_dir():
        raise RuntimeError(f"{r}: el worktree aun no existe (se crea al arrancar)")
    if merging(d):
        raise RuntimeError(f"{r}: tiene un merge a medias: resuelve los conflictos y haz commit, o abortalo")
    cur = git(d, "branch", "--show-current").strip()
    if cur != want:
        raise RuntimeError(f"{r}: el worktree esta en {cur or 'detached'}, no en {want}")
    dest = sync_dest(p, prof, r)
    if not dest:
        raise RuntimeError(f"{r}: no se sabe de que rama traer (sin base ni rama por defecto en origin)")
    job.step(f"{r}: trayendo {dest} de origin")
    try:
        git(d, "fetch", "--quiet", "origin", dest, timeout=120, cancellable=True)
    except RuntimeError as e:
        if not _ref_exists(p, f"refs/heads/{dest}"):
            raise RuntimeError(f"{r}: no se pudo traer {dest}: {e}")
        job.step(f"AVISO {r}: no se pudo traer {dest} de origin ({e}); se usa la rama local")
    ref = dest_ref(p, dest)
    n = rev_count(d, f"HEAD..{ref}")
    if n == 0:
        job.step(f"{r}: ya tiene todo lo de {dest}")
        return False
    src = ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")
    dirty = wt_dirty(d)
    job.step(f"{r}: merge de {src} en {want} ({n} commit{'s' if n != 1 else ''})"
             + (f"; guarda y vuelve a aplicar tus {dirty} fichero{'s' if dirty != 1 else ''} sin commitear"
                if dirty else ""))
    # --autostash: los cambios sin commitear se guardan antes y se vuelven a
    # aplicar despues (con conflictos, al acabar el merge con commit o al abortarlo)
    stashes = len(git(d, "stash", "list").splitlines())
    rc = job.run(["git", "merge", "--no-edit", "--autostash", src], d, 300)
    if rc != 0:
        if merging(d):
            files = git(d, "diff", "--name-only", "--diff-filter=U").split()
            raise RuntimeError(f"{r}: conflictos al traer {dest} en {len(files)} fichero"
                               f"{'s' if len(files) != 1 else ''} ({', '.join(files[:3])}"
                               f"{', …' if len(files) > 3 else ''}): resuelvelos en "
                               f"worktrees/{job.profile}__{r} y haz commit, o aborta el merge"
                               + ("; tus cambios sin commitear vuelven al acabar o abortar" if dirty else ""))
        raise RuntimeError(f"{r}: fallo el merge de {dest} (codigo {rc}); mira la actividad")
    if len(git(d, "stash", "list").splitlines()) > stashes:
        # el merge se hizo, pero tus cambios chocan con lo traido: git los aplica
        # con marcas de conflicto y deja una copia en el stash
        files = git(d, "diff", "--name-only", "--diff-filter=U").split()
        raise RuntimeError(f"{r}: traido {dest}, pero tus cambios sin commitear chocan con lo nuevo en "
                           f"{', '.join(files[:3]) or '?'}{', …' if len(files) > 3 else ''}: quedan con "
                           f"marcas de conflicto en worktrees/{job.profile}__{r} para que los resuelvas; "
                           "una copia sigue en el stash (git stash drop cuando acabes)")
    return True


def sync_restart(job: Job, prof: dict, changed: list[str]) -> list[str]:
    """Reinicia los servicios del espacio que corren y usan lo que ha cambiado
    (su repo o una libreria en local), con sus dependencias si cambiaron sus
    ficheros. Los que no corren lo cogen al arrancar."""
    state, errors, installed = load_state(), [], {}
    for s in profile_services(prof):
        sid = f"{job.profile}/{s}"
        e = state["services"].get(sid)
        if not (e and pid_alive(e["pid"])):
            continue
        svc, _, _, d, _ = _svc_ctx(sid)
        r = svc["repo"]
        if r not in changed and not {n for n, _ in local_libs(sid, state)} & set(changed):
            continue
        if r not in installed:
            installed[r] = True
            libs = install_libs(job, r)
            if deps_needed(r, d, libs):
                try:
                    deps_install(job, r, d, libs)
                except RuntimeError as ex:
                    installed[r] = False
                    errors.append(str(ex))
        if not installed[r]:
            continue
        job.step(f"reiniciando {s}")
        api_down(sid)
        res = api_up(sid, force=True, debug=bool(e.get("debug_port")))
        if not res.get("ok") or res.get("warn"):
            errors.append(f"{s}: {res.get('warn') or res.get('msg')}")
    return errors


def fetched_at(p: Path) -> float | None:
    """Cuando se trajo por ultima vez lo de origin (FETCH_HEAD)."""
    try:
        return (p / git(p, "rev-parse", "--git-path", "FETCH_HEAD").strip()).stat().st_mtime
    except (RuntimeError, OSError):
        return None


def rev_count(p: Path, rng: str) -> int:
    return int(git(p, "rev-list", "--count", rng).strip())


def dest_ref(p: Path, dest: str | None) -> str | None:
    """Ref del destino de una rama: origin/<dest> o, si no esta, la local."""
    for ref in (f"refs/remotes/origin/{dest}", f"refs/heads/{dest}") if dest else ():
        if _ref_exists(p, ref):
            return ref
    return None


def integrated(p: Path, ref: str, dest: str) -> tuple[int, bool | None]:
    """(commits de ref que no estan en dest, si lo que aporta ya esta en dest).
    Con commits propios: si mergear ref en dest no cambiaria nada (merge-tree),
    ya esta dentro, se integrara con merge, squash o rebase. Sin commits
    propios: mergeada si dest tiene un merge suyo; si no, es una rama sin
    trabajo. None: no se sabe (git anterior a 2.38)."""
    own = rev_count(p, f"{dest}..{ref}")
    if own == 0:
        tip = git(p, "rev-parse", ref).strip()
        merges = git(p, "rev-list", "--merges", "--parents", f"{tip}..{dest}").splitlines()
        return 0, any(tip in line.split()[2:] for line in merges)
    res = subprocess.run(["git", "-C", str(p), "merge-tree", "--write-tree", dest, ref],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if res.returncode not in (0, 1):  # 1 = con conflictos: no esta dentro
        return own, None
    return own, res.stdout.split("\n", 1)[0].strip() == git(p, "rev-parse", f"{dest}^{{tree}}").strip()


def stash_counts(p: Path) -> dict[str, int]:
    """Entradas de stash por rama (el stash es comun al repo y sus worktrees)."""
    out: dict[str, int] = {}
    for line in git(p, "stash", "list", "--format=%gs").splitlines():
        if m := re.match(r"(?:WIP on|On) (.+?): ", line):
            out[m[1]] = out.get(m[1], 0) + 1
    return out


def branch_health(p: Path, branch: str, dest: str | None, stash: dict[str, int]) -> dict:
    """Estado de una rama local frente a origin y a su destino. unpushed: commits
    que no estan en origin/<rama> (si nunca se subio, los propios); own: commits
    que no estan en el destino; merged: lo que aporta ya esta en el destino."""
    local, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    dref = dest_ref(p, dest)
    h = {"branch": branch, "dest": dest if dref else None, "pushed": _ref_exists(p, remote),
         "gone": git(p, "for-each-ref", "--format=%(upstream:track)", local).strip() == "[gone]",
         "stash": stash.get(branch, 0), "own": None, "merged": None, "unpushed": None}
    if dref:
        h["own"], h["merged"] = integrated(p, local, dref)
    h["unpushed"] = rev_count(p, f"{remote}..{local}") if h["pushed"] else h["own"]
    h["tags"] = health_tags(h)
    return h


def health_tags(h: dict) -> list[list[str]]:
    """Lo que la UI enseña de la rama: [nivel, texto], nivel ok | info | warn."""
    own, dest, n = h["own"], h["dest"], h["unpushed"]
    plural = lambda k, s: f"{k} {s}{'s' if k != 1 else ''}"
    tags = []
    if h["merged"]:
        tags.append(["ok", f"mergeada en {dest}"])
    elif own == 0:
        tags.append(["info", "al día con origin" if h["branch"] == dest else "sin commits propios"])
    elif h["gone"]:  # tenia upstream y en origin ya no esta. Sin numero: tras un
        tags.append(["warn", "borrada en origin · sin mergear"])  # squash, own cuenta de mas
    elif not h["pushed"]:
        tags.append(["warn", "nunca subida" + (f" · {plural(own, 'commit')}" if own else "")])
    elif n:
        tags.append(["warn", f"{plural(n, 'commit')} sin subir"])
    elif dest:
        tags.append(["info", f"sin mergear en {dest}"])
    else:
        tags.append(["info", "al día con origin"])
    if h["stash"]:
        tags.append(["warn", plural(h["stash"], "stash")])
    return tags


def wt_last_activity(d: Path, changed: list[str]) -> float:
    """Ultima vez que se toco el worktree: movimiento de git en el (commit,
    checkout, reset…: su reflog) o edicion de un fichero con cambios."""
    times = [0.0]
    try:
        gitdir = d / (d / ".git").read_text().split("gitdir:", 1)[1].strip()
        times.append((gitdir / "logs" / "HEAD").stat().st_mtime)
    except (OSError, IndexError):
        pass
    for rel in changed[:500]:
        try:
            times.append((d / rel.rstrip("/")).stat().st_mtime)
        except OSError:
            pass
    return max(times)


_sizes: dict[str, tuple[float, int | None]] = {}
_sizes_thread: threading.Thread | None = None


def _measure(dirs: list[Path]) -> None:
    du = shutil.which("du")
    for d in dirs:
        try:
            if du:  # -s sin seguir enlaces (el .github del worktree apunta al original)
                out = subprocess.run([du, "-sk", str(d)], capture_output=True, text=True,
                                     timeout=300, stdin=subprocess.DEVNULL).stdout
                size = int(out.split()[0]) * 1024
            else:
                size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file() and not f.is_symlink())
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            size = None
        _sizes[str(d)] = (time.time(), size)


def dir_sizes(dirs: list[Path]) -> tuple[dict[str, int | None], bool]:
    """(tamaño en disco de cada carpeta, si aun se esta midiendo). du en un
    node_modules tarda: lo que no esta medido se mide en segundo plano."""
    global _sizes_thread
    now, out, todo = time.time(), {}, []
    for d in dirs:
        hit = _sizes.get(str(d))
        out[str(d)] = hit[1] if hit else None
        if not hit or now - hit[0] > SIZE_TTL:
            todo.append(d)
    busy = bool(_sizes_thread and _sizes_thread.is_alive())
    if todo and not busy:
        _sizes_thread = threading.Thread(target=_measure, args=(todo,), daemon=True)
        _sizes_thread.start()
        busy = True
    return out, busy and any(out[str(d)] is None for d in dirs)


def repo_report(profile: str, r: str, d: Path | None, branch: str | None, readonly: bool,
                dest: str | None, stashes: dict) -> tuple[dict, float]:
    """Estado de un repo de un espacio (o de un worktree suelto) y cuando se toco.
    d: su worktree (None en un espacio in-place: solo cuenta su rama)."""
    on_disk = bool(d and d.is_dir())
    e = {"repo": r, "dir": d.name if on_disk else None, "readonly": readonly,
         "branch": branch, "dirty": 0, "health": None}
    last = 0.0
    try:
        p = repo_path(r)
        if on_disk:
            changed = wt_changes(d)
            e["dirty"], last = len(changed), wt_last_activity(d, changed)
            e["branch"] = git(d, "branch", "--show-current").strip() or None
        if e["branch"] and not readonly and _ref_exists(p, f"refs/heads/{e['branch']}"):
            if r not in stashes:
                stashes[r] = stash_counts(p)
            e["health"] = branch_health(p, e["branch"], dest or integration_branch(p), stashes[r])
    except (RuntimeError, HTTPException) as ex:
        e["error"] = str(ex.detail if isinstance(ex, HTTPException) else ex)
    return e, last


def verdict(running: bool, working: bool, idle: int | None, rows: list[dict]) -> tuple[str, list[str]]:
    """(borrable | revisar | en_uso, motivos). Borrable: su rama ya esta
    mergeada en su destino (las de los demas repos, mergeadas o sin commits
    propios) y no se pierde nada al borrarlo. Revisar: lleva STALE_DAYS sin
    tocarse y no esta mergeado. Si no, en uso."""
    if working:
        return "en_uso", ["está trabajando"]
    if running:
        return "en_uso", ["está arrancado"]
    stale = idle is not None and idle >= STALE_DAYS
    old = [f"sin uso desde hace {idle} días"] if stale else []
    risks, merged, rest = [], [], []
    for e in rows:
        r, h = e["repo"], e["health"]
        if e.get("error"):
            risks.append(f"{r}: {e['error']}")
        if e["dirty"]:
            risks.append(f"{r}: {e['dirty']} fichero{'s' if e['dirty'] != 1 else ''} sin commitear")
        if e["readonly"]:
            continue
        if e["dir"] and not e["branch"]:
            risks.append(f"{r}: worktree sin rama (detached)")
        if not h:
            continue
        if h["stash"]:
            risks.append(f"{r}: {h['stash']} stash")
        if h["merged"]:
            merged.append(f"{r}: mergeada en {h['dest']}")
        elif h["own"] != 0:
            risks.append(f"{r}: " + ", ".join(t for lvl, t in h["tags"] if lvl != "ok" and "stash" not in t)
                         if h["own"] is not None else f"{r}: no se sabe si está mergeada")
        else:  # sin commits propios (o es su propio destino): no hay nada que mergear
            rest.append(f"{r}: {h['tags'][0][1]}")
    if merged and not risks:
        return "borrable", merged + old
    if stale:
        return "revisar", old + risks + rest
    return "en_uso", risks


def cleanup_report() -> dict:
    state = load_state()
    jobs, now = state.get("jobs", {}), time.time()
    stashes: dict = {}
    known = {r["name"] for r in repos()}
    spaces, orphans, sized = {}, [], []
    for name in api_profiles_list():
        prof = load_profile(name) or {}
        if prof.get("env_branch"):
            continue  # los entornos fijos no sobran nunca: se eliminan a mano
        is_wt = bool(prof.get("worktree"))
        rows, times = [], [state.get("used", {}).get(name, 0.0)]
        try:
            times.append(time.mktime(time.strptime(prof.get("created_at", ""), "%Y-%m-%d %H:%M")))
        except ValueError:
            pass
        # in-place: sin carpetas propias, solo el estado de sus ramas en el original
        ro, bases = set(prof.get("readonly", [])), prof.get("bases", {})
        for r, b in prof.get("repos", {}).items():
            if r not in known:
                continue
            d = wt_dir_for(name, r) if is_wt else None
            e, t = repo_report(name, r, d, b, r in ro, bases.get(r), stashes)
            rows.append(e)
            times.append(t)
            if d and d.is_dir():
                sized.append(d)
        last = max(times) or None
        idle = int((now - last) // 86400) if last else None
        working = jobs.get(name, {}).get("status") == "running"
        running = bool(space_ids(name, prof, state))
        v, why = verdict(running, working, idle, rows)
        spaces[name] = {"name": name, "worktree": is_wt, "running": running, "working": working,
                        "last_used": last, "idle_days": idle, "verdict": v, "reasons": why, "repos": rows,
                        "dirs": [str(wt_dir_for(name, e["repo"])) for e in rows if e["dir"]]}
    for o in orphan_worktrees():
        d = WT_DIR / o["dir"]
        prof = load_profile(o["profile"]) or {}
        e, t = repo_report(o["profile"], o["repo"], d, o["branch"], o["branch"] is None,
                           prof.get("bases", {}).get(o["repo"]), stashes)
        idle = int((now - t) // 86400) if t else None
        v, why = verdict(False, False, idle, [e])
        orphans.append({**o, "last_used": t or None, "idle_days": idle, "verdict": v, "reasons": why,
                        "repos": [e], "dirs": [str(d)]})
        sized.append(d)
    sizes, measuring = dir_sizes(sized)
    for x in [*spaces.values(), *orphans]:
        vals = [sizes.get(d) for d in x.pop("dirs")]
        x["size"] = sum(vals) if vals and None not in vals else None
        x["measuring"] = measuring and None in vals
    fetched = {r["name"]: fetched_at(repo_path(r["name"])) for r in repos()}
    oldest = min(fetched.items(), key=lambda kv: kv[1] or 0, default=(None, None))
    return {"stale_days": STALE_DAYS, "spaces": spaces, "orphans": orphans, "measuring": measuring,
            "fetched": {"repo": oldest[0], "at": oldest[1]}, "fetch_job": jobs.get(FETCH_JOB)}


@app.get("/api/cleanup")
def api_cleanup():
    return cleanup_report()


def job_update_envs(job: Job) -> list[str]:
    """Actualizar entornos: git fetch de cada repo (una vez) y cada worktree de
    los entornos parados en lo ultimo de origin/<rama> (los crea si faltan), sin
    instalar ni arrancar nada: al levantarlos ya estan al dia. Los arrancados no
    se tocan (cambiarles el codigo debajo los dejaria a medias): para esos esta
    su "Actualizar", que los vuelve a levantar. Devuelve avisos y errores."""
    state, errors, offline = load_state(), [], set()
    envs = {n: p for n, p in env_profiles().items() if not space_ids(n, p, state)}
    for n in env_profiles():
        if n not in envs:
            job.step(f"{n}: arrancado, no se toca (usa Actualizar en su tarjeta)")
    for r in dict.fromkeys(r for p in envs.values() for r in p.get("repos", {})):
        job.step(f"{r}: trayendo lo nuevo de origin")
        try:
            git(repo_path(r), "fetch", "--prune", "--quiet", timeout=120, cancellable=True)
        except (RuntimeError, HTTPException) as e:
            offline.add(r)
            errors.append(f"{r}: {e.detail if isinstance(e, HTTPException) else e}")
    for n, p in envs.items():
        for r, b in p.get("repos", {}).items():
            if r in offline:
                continue
            job.step(f"{n}: {r} a lo último de {b}")
            try:
                warn = wt_ensure_readonly(r, b, n, fetch=False)
            except (RuntimeError, HTTPException) as e:
                warn = f"{r}: {e.detail if isinstance(e, HTTPException) else e}"
            if warn:
                job.step(f"AVISO {n}: {warn}")
                errors.append(f"{n}: {warn}")
    return errors


@app.post("/api/environments/update")
def api_envs_update():
    """Pone al dia con origin los worktrees de todos los entornos parados."""
    if not env_profiles():
        raise HTTPException(400, "no hay entornos")
    start_job(ENVS_JOB, "update_envs")
    return {"ok": True}


@app.post("/api/cleanup/fetch")
def api_cleanup_fetch():
    start_job(FETCH_JOB, "fetch")
    return {"ok": True}


class CleanupTargets(BaseModel):
    spaces: list[str] = []
    orphans: list[str] = []  # carpetas de worktrees/ (perfil__repo)


class BranchDel(BaseModel):
    repo: str
    branch: str
    local: bool = False
    remote: bool = False


class CleanupRemove(CleanupTargets):
    branches: list[BranchDel] = []  # las del plan que el usuario ha visto y confirmado
    force: bool = False  # perder los cambios sin commitear de los worktrees


def cleanup_targets(t: CleanupTargets) -> list[dict]:
    """Lo que se quiere borrar: [{kind, name, profile, items: [(repo, carpeta)]}].
    Un espacio incluye sus repos, los que tienen ramas suyas apuntadas y las
    carpetas suyas que ya no estan en el perfil (repos que se quitaron)."""
    known = {r["name"] for r in repos()}
    recs = load_state().get("branches", {})
    out = []
    for name in t.spaces:
        prof = load_profile(check_name(name, "perfil"))
        if prof is None:
            raise HTTPException(404, f"perfil no existe: {name}")
        names = list(prof.get("repos", {})) if prof.get("worktree") else []
        names += [e["repo"] for e in recs.get(name, [])]
        names += [d.name.partition("__")[2] for d in WT_DIR.glob(f"{name}__*") if d.is_dir()] if WT_DIR.exists() else []
        out.append({"kind": "space", "name": name, "profile": name, "prof": prof,
                    "items": [(r, wt_dir_for(name, r)) for r in dict.fromkeys(names) if r in known]})
    for dir in t.orphans:
        d = WT_DIR / dir
        if "__" not in dir or "/" in dir or "\\" in dir or not d.is_dir():
            raise HTTPException(404, f"worktree no existe: {dir}")
        prof, _, r = dir.partition("__")
        if r not in known:
            raise HTTPException(404, f"repo desconocido: {r}")
        out.append({"kind": "orphan", "name": dir, "profile": prof, "prof": load_profile(prof) or {},
                    "items": [(r, d)]})
    return out


def branch_kept_by(p: Path, repo: str, branch: str, profile: str, removing: set[Path]) -> str | None:
    """Por que no se puede borrar la rama aunque sea del espacio: protegida,
    la usa otro espacio (o es su base) o esta abierta en otro sitio."""
    if branch in PROTECTED_BRANCHES or branch in (default_branch(p), integration_branch(p)):
        return "rama protegida"
    for f in sorted(PROFILES_DIR.glob("*.toml")) if PROFILES_DIR.exists() else []:
        try:
            other = tomllib.loads(f.read_text())
        except tomllib.TOMLDecodeError:
            continue
        if f.stem != profile and other.get("repos", {}).get(repo) == branch:
            return f"la usa el espacio {f.stem}"
        if other.get("bases", {}).get(repo) == branch:
            return f"es la base del espacio {f.stem}"
    at = branch_open_at(p, branch)
    if at and Path(at).resolve() not in removing:
        return f"está abierta en {place(at)}"
    return None


def branch_plan(profile: str, repo: str, branch: str, new: bool, dest: str | None,
                removing: set[Path], offline: set[str]) -> dict:
    """Que se hace con una rama del espacio al borrarlo: local se borra si no se
    pierde nada (mergeada, sin commits propios o todo subido); la de origin solo
    si la creo el espacio y ya esta mergeada (o no tiene commits propios)."""
    p = repo_path(repo)
    local, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    has_local, has_remote = _ref_exists(p, local), _ref_exists(p, remote)
    e = {"repo": repo, "branch": branch, "local": False, "remote": False,
         "has_local": has_local, "has_remote": has_remote, "keep_local": None, "keep_remote": None}
    why = branch_kept_by(p, repo, branch, profile, removing)
    if why:
        e["keep_local"] = why if has_local else None
        e["keep_remote"] = why if has_remote and new else None
        return e
    dest = dest or integration_branch(p)
    dref = dest_ref(p, dest)
    dname = dest if dref else None
    if has_local:
        own, merged = integrated(p, local, dref) if dref else (None, None)
        unpushed = rev_count(p, f"{remote}..{local}") if has_remote else own
        gone = git(p, "for-each-ref", "--format=%(upstream:track)", local).strip() == "[gone]"
        if merged or own == 0 or unpushed == 0:
            e["local"] = True
        elif gone and not has_remote:
            e["keep_local"] = "borrada en origin y sin mergear"
        elif unpushed:
            e["keep_local"] = (f"{unpushed} commits que solo están en local" if unpushed != 1
                               else "1 commit que solo está en local")
        else:
            e["keep_local"] = "no se sabe si está mergeada"
    if has_remote:
        if not new:
            e["keep_remote"] = None  # ya estaba en origin: no es del espacio, ni se menciona
        elif repo in offline:
            e["keep_remote"] = "sin conexión con origin"
        else:
            own, merged = integrated(p, remote, dref) if dref else (None, None)
            if merged or own == 0:
                e["remote"] = True
            else:
                e["keep_remote"] = f"sin mergear en {dname}" if dname else "no se sabe si está mergeada"
    return e


def target_plan(x: dict, offline: set[str]) -> dict:
    """Plan de borrado de un espacio o worktree suelto: carpetas y ramas."""
    removing = {d.resolve() for _, d in x["items"] if d.is_dir()}
    recs = {(e["repo"], e["branch"]): e["new"]
            for e in load_state().get("branches", {}).get(x["profile"], [])}
    bases = x["prof"].get("bases", {})
    dirs, branches = [], []
    for r, d in x["items"]:
        cands = {b: new for (rr, b), new in recs.items() if rr == r}
        if d.is_dir():
            dirs.append({"repo": r, "dir": d.name, "dirty": wt_dirty(d)})
            try:
                cur = git(d, "branch", "--show-current").strip()
            except RuntimeError:
                cur = ""
            if cur:
                cands.setdefault(cur, False)  # de antes de apuntarlas: solo la local
        for b, new in cands.items():
            e = branch_plan(x["profile"], r, b, new, bases.get(r), removing, offline)
            if e["has_local"] or (new and e["has_remote"]):
                branches.append(e)
    running = x["kind"] == "space" and bool(space_ids(x["name"], x["prof"], load_state()))
    return {"kind": x["kind"], "name": x["name"], "running": running, "dirs": dirs, "branches": branches}


@app.post("/api/cleanup/plan")
def api_cleanup_plan(t: CleanupTargets):
    """Que se borraria (y que se conserva y por que), con origin recien traido."""
    targets = cleanup_targets(t)
    busy = _busy_job()
    if busy:
        raise HTTPException(409, f"espera: {job_who(busy[0])} todavia esta trabajando")
    offline = set()
    for r in sorted({r for x in targets for r, _ in x["items"]}):
        try:
            git(repo_path(r), "fetch", "--prune", "--quiet", timeout=60)
        except RuntimeError:
            offline.add(r)
    return {"targets": [target_plan(x, offline) for x in targets], "offline": sorted(offline)}


def remove_logs(profile: str) -> None:
    keep = {s["name"] for s in services()} | {"actividad"}
    for f in LOGS_DIR.glob(f"{profile}--*.log") if LOGS_DIR.exists() else []:
        if f.stem[len(profile) + 2:] in keep:
            f.unlink(missing_ok=True)


@app.post("/api/cleanup/remove")
def api_cleanup_remove(req: CleanupRemove):
    """Borra espacios y worktrees sueltos: sus carpetas, las ramas confirmadas
    (solo si siguen siendo seguras de borrar) y, de un espacio, su perfil, sus
    logs y su .code-workspace. Con cambios sin commitear: 409 salvo force."""
    targets = cleanup_targets(req)
    busy = _busy_job()
    if busy:
        raise HTTPException(409, f"espera: {job_who(busy[0])} todavia esta trabajando")
    dirs = [(r, d) for x in targets for r, d in x["items"] if d.is_dir()]
    dirty = [f"{d.name} ({n} fichero{'s' if n != 1 else ''})" for _, d in dirs if (n := wt_dirty(d))]
    if dirty and not req.force:
        raise HTTPException(409, "cambios sin commitear en " + ", ".join(dirty) + ": se perderian al borrar")
    # el plan, antes de quitar las carpetas (dicen que rama tenia cada una)
    plans = [target_plan(x, offline=set()) for x in targets]
    for x in targets:
        if x["kind"] == "space" and x["prof"].get("worktree"):
            wt_down_profile(x["name"])
    errors = wt_remove_dirs(dirs, force=True) if dirs else []
    wanted = {(b.repo, b.branch): b for b in req.branches}
    deleted, kept = [], []
    for plan in plans:
        for e in plan["branches"]:
            w, p, b, r = wanted.get((e["repo"], e["branch"])), repo_path(e["repo"]), e["branch"], e["repo"]
            if e["local"] and w and w.local:
                try:
                    git(p, "branch", "-D", b)
                    deleted.append(f"{b} ({r})")
                except RuntimeError as ex:
                    errors.append(f"{r}: no se pudo borrar {b}: {ex}")
            elif e["has_local"]:
                kept.append(f"{b} ({r})" + (f": {e['keep_local']}" if e["keep_local"] else ""))
            if e["remote"] and w and w.remote:
                try:
                    git(p, "push", "--quiet", "origin", "--delete", b, timeout=60)
                    deleted.append(f"origin/{b} ({r})")
                except RuntimeError as ex:
                    errors.append(f"{r}: no se pudo borrar origin/{b}: {ex}")
            elif e["remote"] or e["keep_remote"]:
                kept.append(f"origin/{b} ({r})" + (f": {e['keep_remote']}" if e["keep_remote"] else ""))
    gone = {(x["profile"], r) for x in targets for r, _ in x["items"]}
    spaces = [x["name"] for x in targets if x["kind"] == "space"]
    for name in spaces:
        profile_file(name).unlink(missing_ok=True)
        (WS_DIR / f"{name}.code-workspace").unlink(missing_ok=True)
        remove_logs(name)
    with state_tx() as st:
        for name in spaces:
            if st.get("active_profile") == name:
                st["active_profile"] = None
            for k in ("jobs", "used", "branches"):
                st.get(k, {}).pop(name, None)
        for prof, lst in st.get("branches", {}).items():
            lst[:] = [e for e in lst if (prof, e["repo"]) not in gone]
    return {"ok": not errors, "deleted": deleted, "kept": kept, "errors": errors}


# --- MCP: devws como herramientas para un agente (Copilot, Claude...) ---------
# Mismo proceso y mismas funciones que la UI, en http://127.0.0.1:{web_port}/mcp.
# Las herramientas esperan a que acabe el trabajo en segundo plano y devuelven
# el resultado (con las rutas de los worktrees), asi el agente no tiene que sondear.

MCP_INSTRUCTIONS = """\
devws gestiona un workspace multi-repo: ramas, worktrees y servicios locales.
Un "espacio" es un perfil: in-place (los repos originales) o worktree (una copia
de trabajo por repo en worktrees/{espacio}__{repo}, con sus dependencias).

Cuando usarlo:
- Empieza llamando a devws_status para ver repos, ramas y lo que esta arrancado.
- Si la tarea toca 2 o mas repos, o es una feature/rama nueva que no debe pisar
  lo que hay en los repos originales, propon un espacio worktree (nombre corto,
  repos y rama de cada uno; base si la rama es nueva), pide confirmacion al
  usuario y llama a devws_create_workspace.
- Un cambio pequeno en un solo repo y en su rama actual se hace en el sitio, sin worktree.

Reglas:
- Para explorar o leer codigo no crees nada: lee los repos originales.
- Al crear un espacio no limites `services`: por defecto arranca todos (los de
  repos fuera del espacio, desde su carpeta original), que es lo que se espera.
- Tras crear un espacio, edita SOLO en las rutas que devuelve (dirs), nunca en
  los repos originales. Los repos que no estan en el espacio no se tocan.
- Crear un espacio solo prepara los worktrees (segundos): las dependencias se
  instalan al arrancarlo (devws_start). Si necesitas pasar tests o linters en un
  worktree sin arrancar servicios, llama antes a devws_install_deps. Solo se
  reinstala lo que cambio (uv.lock, package-lock.json...).
- Si a mitad de tarea hace falta otro repo, llama otra vez a
  devws_create_workspace con el mismo nombre y solo ese repo: se anade.
- Un repo que el espacio necesita en una rama pero en el que no se va a
  desarrollar (p. ej. un servicio en desa) va en `readonly`: asi no se abre la
  rama y otros espacios pueden usarla a la vez. No edites ni hagas commits ahi.
- Arrancar un espacio para otro que este corriendo (force) y borrar un espacio
  (devws_remove_workspace) solo con confirmacion explicita del usuario.
- Limpieza: en devws_status cada espacio dice en cleanup si sobra (verdict
  borrable: su rama ya esta mergeada en su destino y no se pierde nada;
  revisar: lleva dias sin uso y no esta mergeado; en_uso). Al acabar una tarea
  o antes de crear otro espacio, si hay espacios borrables, proponle al usuario
  borrarlos (con sus ramas) y espera su confirmacion. De los de revisar, dile
  como estan; no los borres.
- Commits y push los hace el agente con git dentro de cada worktree, como siempre.
- Entornos fijos (environments en devws_status): p. ej. desa o inte, todos sus
  repos en lo ultimo de origin/<rama> en solo lectura (worktrees/{entorno}__{repo}).
  Sirven para levantar un entorno de referencia con devws_start_environment (o
  pararlo con devws_stop_environment); no se desarrolla en ellos ni se hacen
  commits. Por repo, behind = commits de origin que aun no tiene (se ponen al
  dia al levantarlo). Los crea y edita el usuario desde la UI.
- Librerias: si una libreria (libraries) esta en el espacio (y no en solo
  lectura), los servicios que la consumen la usan desde el codigo local del
  espacio (local_libs del servicio; va en su PYTHONPATH), aunque el servicio
  corra desde su carpeta original; sus dependencias se instalan sin pedir la
  libreria al indice (va editable desde el espacio), asi que vale aunque pidan
  una version aun sin publicar. Un cambio en la libreria se ve al reiniciar
  el servicio. Para usar la version publicada: published_libs.
- Traer (devws_update_branch): para ir al dia con lo que mergean otros en el
  destino de una rama (su base, p. ej. desa), merge de origin/<destino> en el
  worktree; nunca rebase ni push. Lo que haya sin commitear se guarda y se
  vuelve a aplicar (--autostash). Con conflictos queda a medias: se resuelven y
  commit, o devws_abort_merge.
- Depurar: devws_debug_service reinicia un servicio python del espacio activo
  con debugpy (sin --reload) y devuelve la configuracion attach de VS Code. El
  .code-workspace del espacio ya trae una por servicio ("devws: <servicio>").
  En devws_status, debug_port en un servicio = esta corriendo en depuracion.
- Variables de entorno: cada servicio usa el .env de su repo original; un
  espacio (o entorno) puede pisar variables para todos sus servicios (env) o
  para uno (service_env), con devws_set_env o al crearlo. Solo si el usuario
  lo pide. Se aplican al (re)arrancar el servicio.
- Estado de un servicio: up, starting, down, crashed (devws lo arranco y su
  proceso murio: mira su log), other_space (su puerto lo usa el servicio de otro
  espacio, en owner) o external (lo usa algo que no es de devws).

Anadir un repo o configurar su arranque (devws_add_repo, devws_configure_startup):
- En devws_status, un repo con startup=null no se puede arrancar: si la tarea lo
  necesita, ofrece configurarlo.
- Averigua el arranque leyendo el repo: .vscode/launch.json (la configuracion de
  depuracion suele tener modulo, app y argumentos), pyproject.toml / package.json
  (scripts start/dev), README, y PORT en .env. Copia el estilo de los servicios
  que ya hay en devws_status (p. ej. "./.venv/bin/python -m uvicorn ..." para
  python, "npm run start -- --port {port}" para npm).
- El comando es una lista de argumentos; {port} se sustituye por el puerto. Corre
  en la carpeta del repo (o de su worktree) con su .env. Usa un puerto que no
  tenga ya otro servicio.
- Dependencias (install): por defecto "uv sync" (python) o "npm install" (npm),
  que devws ejecuta en un worktree al arrancarlo o con devws_install_deps. Si el repo usa otra cosa (poetry,
  pnpm, yarn, pip install -r ..., un Makefile), pasala en install.
- Si el repo no tiene nada que arrancar y otros repos dependen de el (aparece en
  su pyproject.toml), es una libreria: library = esos repos.
- Propon al usuario el arranque (nombre, puerto, comando) y pide confirmacion
  antes de guardarlo: se escribe en config.toml.
"""

mcp = MCPServer("devws", instructions=MCP_INSTRUCTIONS)


def tool_call(fn, *args, **kwargs):
    """Errores de la API (HTTPException) como error de herramienta legible."""
    try:
        return fn(*args, **kwargs)
    except HTTPException as e:
        raise ToolError(str(e.detail))


def wait_job_done(profile: str, timeout: float = 1800) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = load_state().get("jobs", {}).get(profile) or {}
        if job.get("status") != "running":
            break
        time.sleep(1)
    else:
        raise ToolError(f"{profile}: sigue trabajando tras {timeout:.0f}s; mira devws_status")
    out = {"status": job.get("status"), "error": job.get("error")}
    if job.get("status") == "error":
        f = job_log(profile)
        out["log"] = f.read_text(errors="replace").splitlines()[-25:] if f.exists() else []
    return out


def space_info(name: str) -> dict:
    prof = load_profile(name) or {}
    state = load_state()
    is_wt = bool(prof.get("worktree"))
    svc_ids = [f"{name}/{s}" if is_wt else s for s in profile_services(prof)]
    conns = tcp_conns()
    known = {r["name"] for r in repos()}
    return {
        "name": name,
        "worktree": is_wt,
        "repos": prof.get("repos", {}),
        "readonly": prof.get("readonly", []),
        "dirs": {r: str(wt_dir_for(name, r) if is_wt else repo_path(r))
                 for r in prof.get("repos", {}) if r in known},
        "active": state.get("active_profile") == name,
        "published_libs": prof.get("published_libs", []),
        "env": prof.get("env", {}),
        "service_env": prof.get("service_env", {}),
        "sync": sync_status(name, prof),
        "services": [{**{k: st[k] for k in ("name", "port", "status", "local_libs", "env_stale")
                         if st.get(k) or k not in ("local_libs", "env_stale")},
                      **({"debug_port": st["debug_port"]} if st.get("debugging") else {})}
                     for st in (service_status(i, service(i.split("/")[-1]), state, conns) for i in svc_ids)],
    }


def env_info(name: str, prof: dict) -> dict:
    st = env_status(name, prof)
    info = space_info(name)
    return {"name": name, "branch": st["branch"], "active": info["active"], "dirs": info["dirs"],
            "repos": st["repos"], "fetched_at": st["fetched_at"], "services": info["services"],
            "env": info["env"], "service_env": info["service_env"]}


def env_or_error(name: str) -> dict:
    prof = load_profile(name)
    if prof is None or not prof.get("env_branch"):
        raise ToolError(f"no existe el entorno {name}; los entornos estan en devws_status (environments)")
    return prof


@mcp.tool()
def devws_status() -> dict:
    """Estado del workspace: repos (ruta, rama actual, cambios sin commitear),
    espacios (perfiles) con sus rutas, cual esta arrancado, trabajos en curso y,
    por espacio, si ya sobra (cleanup: verdict borrable | revisar | en_uso,
    dias sin uso y por que)."""
    state = load_state()
    clean = cleanup_report()["spaces"]
    envs = env_profiles()
    return {
        "workspace_root": str(WORKSPACE_ROOT),
        "repos": [{"name": r["name"], "path": str(repo_path(r["name"])), "kind": r.get("kind"),
                   "current": st.get("current"), "dirty": st.get("dirty"), "error": st.get("error"),
                   "startup": st.get("startup"), "install": st.get("install")}
                  for r, st in zip(repos(), api_repos())],
        "services": [{"name": s["name"], "repo": s["repo"], "port": s["port"], "cmd": s["cmd"]}
                     for s in services()],
        "libraries": CONFIG.get("libraries", []),
        "active_profile": state.get("active_profile"),
        "spaces": [{**space_info(n), "cleanup": {k: clean[n][k] for k in ("verdict", "idle_days", "reasons")}}
                   for n in api_profiles_list() if n in clean],
        "environments": [env_info(n, p) for n, p in envs.items()],
        "jobs": {p: j for p, j in state.get("jobs", {}).items() if j.get("status") == "running"},
    }


@mcp.tool()
def devws_create_workspace(name: str, repos: dict[str, str], bases: dict[str, str] | None = None,
                           services: list[str] | None = None, start: bool = False,
                           readonly: list[str] | None = None,
                           published_libs: list[str] | None = None,
                           env: dict[str, str] | None = None,
                           service_env: dict[str, dict[str, str]] | None = None) -> dict:
    """Crea (o amplia, si ya existe) un espacio worktree: deja cada worktree en
    su rama, sin instalar dependencias (se instalan al arrancar o con
    devws_install_deps). Devuelve en `dirs` la ruta de cada worktree: edita ahi.

    name: nombre corto del espacio (letras, numeros, . _ -), p. ej. la feature.
    repos: repo -> rama. Si la rama no existe se crea desde bases[repo] o desde
      la rama por defecto de origin.
    readonly: repos de `repos` que solo se usan, no se desarrollan (p. ej. un
      servicio que debe correr en desa): su worktree queda en lo ultimo de la
      rama sin abrirla (HEAD detached), asi otros espacios pueden usar la misma
      rama a la vez. No hagas commits en ellos.
    published_libs: NO lo pases salvo que el usuario lo pida. Una libreria
      (libraries) que esta en el espacio la usan sus consumidores desde el codigo
      local del espacio (local_libs de cada servicio); las de esta lista, desde
      su version publicada (la instalada en su venv).
    services: NO lo pases salvo que el usuario pida arrancar solo algunos: sin
      el, el espacio arranca todos los servicios (los de repos que no estan en el
      espacio corren desde su carpeta original).
    env, service_env: NO los pases salvo que el usuario pida variables de
      entorno. env: variables para todos los servicios del espacio;
      service_env: servicio -> variables solo suyas. Pisan las del .env del
      repo. Al ampliar un espacio, las que pases se suman a las que ya tiene.
    start: arrancar tambien los servicios (para el espacio que este corriendo).
    """
    old = load_profile(name)
    if old is not None and not old.get("worktree"):
        raise ToolError(f"{name} es un perfil in-place; usa otro nombre")
    if old is not None and old.get("env_branch"):
        raise ToolError(f"{name} es un entorno fijo; usa otro nombre")
    for r in repos:
        tool_call(repo_path, r)
    if old is None:
        req = ProfileIn(name=name, repos=repos, worktree=True, services=services or [], bases=bases or {},
                        readonly=readonly or [], published_libs=published_libs or [],
                        env=env or {}, service_env=service_env or {})
        tool_call(api_profiles_save, req)
    else:
        req = profile_in(name, old)
        req.repos = {**req.repos, **repos}
        req.bases = {**req.bases, **(bases or {})}
        req.readonly = [r for r in req.readonly if r not in repos] + (readonly or [])
        if published_libs is not None:
            req.published_libs = published_libs
        if services is not None:
            req.services = services
        req.env = {**req.env, **(env or {})}
        for s, vs in (service_env or {}).items():
            req.service_env = {**req.service_env, s: {**req.service_env.get(s, {}), **vs}}
        tool_call(api_profiles_update, req)
    if start:
        tool_call(api_profile_start, name, force=True)
    else:
        tool_call(start_job, name, "prepare")
    return {**wait_job_done(name), **space_info(name)}


@mcp.tool()
def devws_set_env(name: str, env: dict[str, str] | None = None,
                  service_env: dict[str, dict[str, str]] | None = None) -> dict:
    """Variables de entorno de un espacio o entorno fijo, que pisan las del .env
    del repo (y las de fuera). REEMPLAZA las que tenga: lee antes env y
    service_env en devws_status y pasa la lista completa. env: para todos sus
    servicios; service_env: servicio -> variables solo suyas (pisan las de env).
    Para quitarlas todas, pasa ambos vacios. Si el espacio corre, se aplican al
    reiniciar cada servicio (env_stale en el servicio = hay que reiniciarlo)."""
    tool_call(api_profile_env, name, SpaceEnv(env=env or {}, service_env=service_env or {}))
    return space_info(name)


@mcp.tool()
def devws_debug_service(service: str, space: str | None = None) -> dict:
    """Reinicia un servicio python con debugpy escuchando en su puerto de
    depuracion, para engancharse desde VS Code (configuracion en `attach`).
    space: el espacio (activo) del servicio; sin el, el servicio en su carpeta original.
    Para volver al modo normal, reinicialo desde la UI o arranca el espacio."""
    prof = load_profile(space) if space else None
    if space and prof is None:
        raise ToolError(f"no existe el espacio {space}")
    sid = f"{space}/{service}" if prof and prof.get("worktree") else service
    svc = tool_call(_svc_ctx, sid)[0]
    tool_call(api_down, sid)
    r = tool_call(api_up, sid, debug=True)
    return {**r, "attach": debug_attach(svc)}


@mcp.tool()
def devws_install_deps(name: str) -> dict:
    """Instala las dependencias de los worktrees del espacio (solo las que
    cambiaron) sin arrancar servicios: para pasar tests o linters en ellos."""
    tool_call(api_profile_install, name)
    return {**wait_job_done(name), **space_info(name)}


@mcp.tool()
def devws_update_branch(name: str, repo: str | None = None) -> dict:
    """Traer: merge en las ramas del espacio (o solo en la de `repo`) de lo nuevo
    de su destino en origin (su base; si no, desa, develop o la rama por defecto).
    Por repo, en `sync` de devws_status: dest, behind (commits que le faltan) y
    merging. Los cambios sin commitear se guardan y se vuelven a aplicar
    (--autostash). Con conflictos el merge queda a medias en el worktree
    (los cambios vuelven al acabarlo o abortarlo): resolverlos y hacer commit, o
    devws_abort_merge. Reinicia los servicios afectados que corran. No hace push."""
    tool_call(api_profile_sync, name, repo=repo)
    return {**wait_job_done(name), **space_info(name)}


@mcp.tool()
def devws_abort_merge(name: str, repo: str) -> dict:
    """Aborta el merge a medias (con conflictos) que dejo traer en un repo del espacio."""
    tool_call(api_profile_sync_abort, name, repo)
    return space_info(name)


@mcp.tool()
def devws_start(name: str, force: bool = False) -> dict:
    """Arranca un espacio (prepara/checkout + servicios). Si hay otro arrancado
    falla salvo force=true, que lo para antes: pide confirmacion al usuario."""
    tool_call(api_profile_start, name, force=force)
    return {**wait_job_done(name), **space_info(name)}


@mcp.tool()
def devws_stop(name: str) -> dict:
    """Para los servicios de un espacio."""
    tool_call(api_profile_stop, name)
    return {**wait_job_done(name), **space_info(name)}


@mcp.tool()
def devws_start_environment(name: str, force: bool = False) -> dict:
    """Levanta un entorno fijo (p. ej. desa): pone cada repo en lo ultimo de
    origin/<rama> (git fetch), instala lo que haya cambiado y arranca sus
    servicios. Si hay otro espacio o entorno arrancado falla salvo force=true,
    que lo para antes: pide confirmacion al usuario."""
    prof = env_or_error(name)
    tool_call(api_profile_start, name, force=force)
    return {**wait_job_done(name), **env_info(name, prof)}


@mcp.tool()
def devws_update_environments() -> dict:
    """Pone al dia con origin todos los entornos parados (fetch y cada worktree
    en lo ultimo de su rama), sin arrancarlos. Los arrancados no se tocan."""
    tool_call(api_envs_update)
    return {**wait_job_done(ENVS_JOB), "environments": [env_info(n, p) for n, p in env_profiles().items()]}


@mcp.tool()
def devws_stop_environment(name: str) -> dict:
    """Para los servicios de un entorno fijo."""
    prof = env_or_error(name)
    tool_call(api_profile_stop, name)
    return {**wait_job_done(name), **env_info(name, prof)}


@mcp.tool()
def devws_remove_workspace(name: str, force: bool = False, delete_branches: bool = True) -> dict:
    """Elimina un espacio: para sus servicios y borra sus worktrees, su perfil y
    sus logs. Con delete_branches (por defecto) borra tambien las ramas que devws
    creo para el: la local si no se pierde nada (mergeada, sin commits propios o
    todo subido) y la de origin si la creo el espacio y ya esta mergeada. Nunca
    ramas protegidas (main, develop, desa, inte, prod...), ni de otros espacios,
    ni las de origin que ya existian. Devuelve lo borrado (deleted) y lo que se
    conserva y por que (kept). Con cambios sin commitear falla salvo force=true,
    que los pierde: solo con confirmacion explicita del usuario."""
    plan = tool_call(api_cleanup_plan, CleanupTargets(spaces=[name]))
    branches = [BranchDel(repo=e["repo"], branch=e["branch"], local=e["local"], remote=e["remote"])
                for t in plan["targets"] for e in t["branches"]] if delete_branches else []
    return tool_call(api_cleanup_remove, CleanupRemove(spaces=[name], branches=branches, force=force))


@mcp.tool()
def devws_add_repo(path: str, name: str | None = None, kind: str | None = None,
                   service: ServiceIn | None = None, library: list[str] | None = None,
                   install: list[str] | None = None) -> dict:
    """Registra un repo git en devws, con su arranque si se indica.

    path: ruta absoluta del repo (admite ~).
    name: por defecto, el nombre de la carpeta. kind: "python" o "npm" (por
      defecto npm si hay package.json, si no python): decide como se instalan
      las dependencias en los worktrees.
    service: como arrancarlo, {name, port, cmd: [args con {port}]}.
    library: si es una libreria, los repos que la usan (en vez de service).
    install: instalador de dependencias en los worktrees (por defecto uv sync /
      npm install segun kind; [] = no instalar nada).
    Sin service ni library se registra pendiente de configurar el arranque.
    """
    d = Path(path).expanduser()
    if kind is None:
        kind = "npm" if (d / "package.json").exists() else "python"
    body = RepoIn(name=name or d.name, path=path, kind=kind, service=service, library=library,
                  install=install)
    tool_call(api_repos_add, body)
    return next(r for r in devws_status()["repos"] if r["name"] == body.name)


@mcp.tool()
def devws_configure_startup(repo: str, service: ServiceIn | None = None,
                            library: list[str] | None = None, install: list[str] | None = None) -> dict:
    """Configura el arranque de un repo registrado que aun no lo tiene
    (startup=null en devws_status): un servicio {name, port, cmd: [args con
    {port}]} o, si es una libreria, los repos que la usan. install: instalador
    de dependencias si no es el de su kind ([] = no instalar nada)."""
    tool_call(api_repos_startup, repo, StartupIn(service=service, library=library, install=install))
    return next(r for r in devws_status()["repos"] if r["name"] == repo)


@mcp.tool()
def devws_repo_config(repo: str) -> dict:
    """Configuracion completa de un repo: carpeta, tipo, instalador de
    dependencias, ficheros que se copian al worktree, si tiene .env, y su
    arranque (servicios con puerto y comando, o libreria). Usala cuando un
    servicio no arranca bien, junto con los logs."""
    return tool_call(repo_config, repo)


@mcp.tool()
def devws_update_repo(repo: str, path: str | None = None, kind: str | None = None,
                      install: list[str] | None = None, copy_files: list[str] | None = None,
                      services: list[ServiceIn] | None = None, library: list[str] | None = None) -> dict:
    """Cambia la configuracion de un repo; solo los campos que se pasan.
    services: sus servicios por nombre (no se renombran) con port y cmd nuevos.
    Pide confirmacion al usuario antes: se escribe en config.toml."""
    body = RepoUpdate(path=path, kind=kind, install=install, copy_files=copy_files,
                      services=services, library=library)
    return tool_call(api_repos_update, repo, body)


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


reset_interrupted_jobs()
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
# al final: atiende /mcp y lo que no haya resuelto ninguna ruta de arriba
app.mount("/", mcp.streamable_http_app(stateless_http=True, json_response=True))


if __name__ == "__main__":
    import uvicorn
    print(f"devws en http://127.0.0.1:{WEB_PORT}")
    uvicorn.run(app, host="127.0.0.1", port=WEB_PORT, log_level="warning")
