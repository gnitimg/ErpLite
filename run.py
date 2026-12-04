#!/usr/bin/env python3
"""统一启动入口：python run.py [--dev] | stop | status"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND_DIR, FRONTEND_DIR = ROOT / "backend", ROOT / "frontend"
VENV_DIR = ROOT / ".venv"
VENV_PY = VENV_DIR / (Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python")
FRONTEND_DIST = FRONTEND_DIR / "dist"
LOCAL_JWT_SECRET_FILE = ROOT / ".erp-runtime" / "jwt-secret"

MYSQL_PORT, MYSQL_HOST = 3307, "127.0.0.1"
MYSQL_DATA_DIR = ROOT / "mysql-data"
MYSQL_INITIALIZED_FLAG = ROOT / ".mysql-initialized"
MYSQL_CONFIG, MYSQL_INIT_CONFIG = ROOT / ".mysql-local.ini", ROOT / ".mysql-init.ini"
MYSQL_PID_FILE = MYSQL_DATA_DIR / "mysql-local.pid"
MYSQL_ERROR_LOG = ROOT / "logs" / "mysql.err.log"
INIT_SQL = ROOT / "database" / "init_mysql.sql"
ROOT_PASSWORD = "LocalRoot@2026!"
BACKEND_HOST, BACKEND_PORT, FRONTEND_DEV_PORT = "0.0.0.0", 8000, 3333


class Color:
    HEADER, OK, WARN, ERR, RESET = "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[0m"


def _c(text: str, color: str) -> str:
    return f"{color}{text}{Color.RESET}" if (sys.stdout.isatty() and os.environ.get("NO_COLOR") is None) else text


def info(msg: str) -> None: print(_c(f"[ERP] {msg}", Color.HEADER))
def ok(msg: str) -> None: print(_c(f"[OK]   {msg}", Color.OK))
def warn(msg: str) -> None: print(_c(f"[WARN] {msg}", Color.WARN))
def err(msg: str) -> None: print(_c(f"[ERR]  {msg}", Color.ERR), file=sys.stderr)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    kwargs.setdefault("cwd", str(ROOT))
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    res = subprocess.run(cmd, **kwargs)
    if res.returncode != 0:
        err("命令执行失败: " + " ".join(cmd))
        if res.stdout:
            print(res.stdout[-2000:])
        if res.stderr:
            print(res.stderr[-2000:], file=sys.stderr)
        raise RuntimeError("命令执行失败")
    return res


def which(name: str) -> str | None:
    return shutil.which(name)


def load_project_environment() -> None:
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (p.strip() for p in line.split("=", 1))
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        if k:
            os.environ.setdefault(k, v)


def uses_bundled_mysql(environment: dict[str, str] | None = None) -> bool:
    env = environment or os.environ
    if env.get("ERP_DATABASE_URL", "").strip():
        return False
    return env.get("ERP_MYSQL_HOST", MYSQL_HOST).strip().lower() in {"127.0.0.1", "localhost", "::1"} and env.get("ERP_MYSQL_PORT", str(MYSQL_PORT)).strip() == str(MYSQL_PORT)


def persistent_local_jwt_secret(path: Path | None = None) -> str:
    path = path or LOCAL_JWT_SECRET_FILE
    try:
        existing = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        existing = ""
    if len(existing) >= 64:
        return existing
    path.parent.mkdir(parents=True, exist_ok=True)
    val = secrets.token_hex(32)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    tmp.write_text(val, encoding="ascii")
    if os.name != "nt":
        tmp.chmod(0o600)
    os.replace(tmp, path)
    return val


def ensure_venv() -> Path:
    if not VENV_PY.exists():
        info("未检测到虚拟环境，正在创建 .venv ...")
        run([sys.executable, "-m", "venv", str(VENV_DIR)])
    info("校验后端依赖 ...")
    run([str(VENV_PY), "-m", "pip", "install", "-r", str(BACKEND_DIR / "requirements.txt")])
    ok("后端依赖就绪。")
    return VENV_PY


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", f"Get-Process -Id {pid} -ErrorAction SilentlyContinue"], capture_output=True, text=True)
            return r.returncode == 0 and str(pid) in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _mysql_running_pid() -> int | None:
    if not MYSQL_PID_FILE.exists():
        return None
    try:
        pid = int(MYSQL_PID_FILE.read_text().strip())
    except (ValueError, OSError):
        return None
    return pid if _pid_alive(pid) else None


def _port_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def _wait_mysql(timeout: float = 40.0) -> None:
    dl = time.time() + timeout
    while time.time() < dl:
        if _port_listening(MYSQL_HOST, MYSQL_PORT):
            return
        time.sleep(0.5)
    raise RuntimeError(f"本地 MySQL 未在 {int(timeout)}s 内就绪，请检查日志：{MYSQL_ERROR_LOG}")


def _migrate_legacy_mysql_datadir() -> None:
    if MYSQL_DATA_DIR != ROOT / "mysql-data":
        return
    legacy = ROOT / ".mysql-data"
    if not legacy.exists():
        return
    if MYSQL_DATA_DIR.exists():
        raise RuntimeError(f"同时发现旧数据目录 {legacy} 和新数据目录 {MYSQL_DATA_DIR}；为保护业务数据，未自动合并或删除，请先人工核对并备份。")
    info(f"将旧 MySQL 数据目录安全迁移到 {MYSQL_DATA_DIR.name} ...")
    try:
        os.replace(legacy, MYSQL_DATA_DIR)
    except OSError as error:
        raise RuntimeError(f"MySQL 数据目录迁移失败；未删除任何文件。请先备份 {legacy} 后人工处理。") from error


def find_mysql_binaries() -> tuple[str, str, str]:
    bins = {n: which(n) for n in ("mysqld", "mysql", "mysqladmin")}
    missing = [n for n, p in bins.items() if not p]
    if missing:
        err("未在 PATH 中找到 MySQL 可执行文件: " + ", ".join(missing))
        err("请确认本机已安装 MySQL Server 8 并将 bin 目录加入系统 PATH。")
        sys.exit(1)
    return bins["mysqld"], bins["mysql"], bins["mysqladmin"]  # type: ignore[return-value]


def start_mysql() -> bool:
    mysqld, mysql, _ = find_mysql_binaries()
    if _mysql_running_pid():
        ok(f"本地 MySQL 已在运行 (127.0.0.1:{MYSQL_PORT})。")
        return False
    if _port_listening(MYSQL_HOST, MYSQL_PORT):
        ok(f"端口 {MYSQL_PORT} 上已有 MySQL 服务，本次启动将复用它。")
        return False
    _migrate_legacy_mysql_datadir()
    MYSQL_DATA_DIR.mkdir(exist_ok=True)
    (ROOT / "logs").mkdir(exist_ok=True)
    base = str(Path(mysqld).resolve().parents[1]).replace("\\", "/")
    ddir = str(MYSQL_DATA_DIR).replace("\\", "/")
    common = ["[mysqld]", f"basedir={base}", f"datadir={ddir}", f"innodb-undo-directory={ddir}", "innodb-undo-log-truncate=OFF"]
    MYSQL_INIT_CONFIG.write_text("\n".join(common) + "\n", encoding="ascii")
    MYSQL_CONFIG.write_text("\n".join(common + [
        f"port={MYSQL_PORT}", "bind-address=127.0.0.1", "mysqlx=0",
        "character-set-server=utf8mb4", "collation-server=utf8mb4_0900_ai_ci",
        f"pid-file={str(MYSQL_PID_FILE).replace(chr(92), '/')}",
        f"log-error={str(MYSQL_ERROR_LOG).replace(chr(92), '/')}",
    ]) + "\n", encoding="ascii")
    init_now = False
    if not (MYSQL_DATA_DIR / "mysql").exists():
        info("初始化 MySQL 数据目录（仅首次） ...")
        run([mysqld, f"--defaults-file={MYSQL_INIT_CONFIG}", "--initialize-insecure"])
        init_now = True
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0  # type: ignore[attr-defined]
    info("启动本地 MySQL ...")
    proc = subprocess.Popen([mysqld, f"--defaults-file={MYSQL_CONFIG}"], cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    try:
        _wait_mysql()
    except RuntimeError as error:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        raise RuntimeError(f"MySQL 启动失败；为保护现有业务数据，未执行任何自动重置。请先备份 {MYSQL_DATA_DIR}，检查日志 {MYSQL_ERROR_LOG}，必要时使用 ERP 备份恢复。") from error
    if not MYSQL_INITIALIZED_FLAG.exists():
        if init_now:
            info("导入 ERP 数据库结构（仅首次） ...")
            run([mysql, "--protocol=TCP", f"--host={MYSQL_HOST}", f"--port={MYSQL_PORT}", "--user=root", "-e", INIT_SQL.read_text(encoding="utf-8")])
        elif not (MYSQL_DATA_DIR / "lite_erp").exists():
            raise RuntimeError("MySQL 数据目录已经初始化，但 ERP schema 和初始化标记均不存在；为保护可能存在的数据，拒绝自动重置或重新初始化。")
        else:
            warn("初始化标记缺失，但检测到既有 ERP schema；保留数据并重建旁路标记。")
        MYSQL_INITIALIZED_FLAG.write_text(time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="utf-8")
    ok(f"本地 MySQL 已就绪 (PID {proc.pid}, 127.0.0.1:{MYSQL_PORT})。")
    return True


def stop_mysql() -> None:
    _, _, mysqladmin = find_mysql_binaries()
    if not _mysql_running_pid():
        print("本地 MySQL 未运行。")
        return
    env = {**os.environ, "MYSQL_PWD": ROOT_PASSWORD}
    try:
        subprocess.run([mysqladmin, "--protocol=TCP", f"--host={MYSQL_HOST}", f"--port={MYSQL_PORT}", "--user=root", "shutdown"], env=env, check=False, capture_output=True, text=True)
        ok("本地 MySQL 已停止。")
    except FileNotFoundError:
        warn("未找到 mysqladmin，无法优雅关闭 MySQL。")


def status_mysql() -> int:
    pid = _mysql_running_pid()
    if pid:
        print(_c(f"[OK]   本地 MySQL 正在运行 (PID {pid}, 127.0.0.1:{MYSQL_PORT})。", Color.OK))
        return 0
    print(_c("[WARN] 本地 MySQL 未运行。", Color.WARN))
    return 1


def ensure_frontend_dist() -> bool:
    dist_idx = FRONTEND_DIST / "index.html"
    inputs = [FRONTEND_DIR / "package.json", FRONTEND_DIR / "pnpm-lock.yaml", *FRONTEND_DIR.glob("vite.config.*"), *FRONTEND_DIR.glob("tsconfig*.json")]
    if (FRONTEND_DIR / "src").exists():
        inputs.extend(p for p in (FRONTEND_DIR / "src").rglob("*") if p.is_file())
    newest = max((p.stat().st_mtime for p in inputs if p.exists()), default=0)
    if dist_idx.exists() and dist_idx.stat().st_mtime >= newest:
        ok("前端 dist 已是最新版本。")
        return True
    pnpm = which("pnpm")
    if not pnpm:
        err("前端 dist 缺失或已过期，且未检测到 pnpm；生产启动已停止。")
        return False
    info("前端 dist 缺失或已过期，正在重新构建 ...")
    try:
        run([pnpm, "install", "--frozen-lockfile"], cwd=str(FRONTEND_DIR))
        run([pnpm, "run", "build:checked"], cwd=str(FRONTEND_DIR))
        ok("前端构建完成。")
        return True
    except RuntimeError:
        return False


class ProcessGroup:
    def __init__(self) -> None:
        self._procs: list[subprocess.Popen] = []
        self._lock, self._stopped = threading.Lock(), False

    def add(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.append(proc)

    def stop_all(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            for proc in reversed(self._procs):
                self._terminate(proc)

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False) if os.name == "nt" else proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _wait_http(url: str, timeout: float = 30.0, expect_lt_500: bool = True, expect_erp_ready: bool = False, process: subprocess.Popen | None = None) -> None:
    dl, last_err = time.time() + timeout, None
    while time.time() < dl:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"服务进程已退出（退出码 {process.returncode}）")
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if expect_erp_ready:
                    pl = json.load(r)
                    if r.status == 200 and pl.get("service") == "lite-erp" and pl.get("database") == "ready":
                        return
                elif not expect_lt_500 or r.status < 500:
                    return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(0.5)
    raise RuntimeError(f"等待 {url} 就绪超时：{last_err}")


def _stream(prefix: str, stream) -> None:
    try:
        for line in stream:
            t = (line if isinstance(line, str) else line.decode(errors="replace")).rstrip()
            if t:
                print(f"{prefix} {t}")
    except Exception:
        pass


def backend_environment(dev: bool) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("ERP_MYSQL_HOST", MYSQL_HOST)
    env.setdefault("ERP_MYSQL_PORT", str(MYSQL_PORT))
    env.setdefault("ERP_ENV", "dev" if dev else "production")
    if uses_bundled_mysql(env):
        env.setdefault("ERP_BUNDLED_LOCAL_MYSQL", "1")
        env.setdefault("ERP_MYSQL_PASSWORD", "LiteErp@2026!")
        if not env.get("ERP_JWT_SECRET", "").strip():
            env["ERP_JWT_SECRET"] = persistent_local_jwt_secret()
    env["PYTHONUTF8"], env["PYTHONIOENCODING"] = "1", "utf-8"
    return env


def _spawn_logged(cmd: list[str], cwd: Path, prefix: str, env: dict[str, str] | None = None) -> ProcessGroup:
    cf = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0  # type: ignore[attr-defined]
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1, text=True, encoding="utf-8", errors="replace", creationflags=cf)
    grp = ProcessGroup()
    grp.add(proc)
    threading.Thread(target=_stream, args=(_c(prefix, Color.HEADER), proc.stdout), daemon=True).start()
    return grp


def start_backend(dev: bool) -> ProcessGroup:
    py, env = ensure_venv(), backend_environment(dev)
    info(f"启动后端 (http://{BACKEND_HOST}:{BACKEND_PORT}) ...")
    grp = _spawn_logged([str(py), "-m", "uvicorn", "app.main:app", "--host", BACKEND_HOST, "--port", str(BACKEND_PORT)], BACKEND_DIR, "[api]  ", env)
    try:
        _wait_http(f"http://127.0.0.1:{BACKEND_PORT}/api/health", timeout=180, expect_erp_ready=True, process=grp._procs[0])
    except Exception:
        grp.stop_all()
        raise
    ok("后端已就绪。")
    return grp


def start_frontend_dev() -> ProcessGroup:
    pnpm = which("pnpm") or which("npx")
    if not pnpm:
        err("未检测到 pnpm/npx，跳过前端开发服务器。")
        return ProcessGroup()
    info(f"启动前端开发服务器 (http://localhost:{FRONTEND_DEV_PORT}) ...")
    grp = _spawn_logged([pnpm, "run", "dev"], FRONTEND_DIR, "[web]  ")
    _wait_http(f"http://localhost:{FRONTEND_DEV_PORT}/", expect_lt_500=False, process=grp._procs[0])
    ok("前端开发服务器已就绪。")
    return grp


def _running_erp_health() -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{BACKEND_PORT}/api/health", timeout=2) as r:
            p = json.load(r)
        return p if p.get("service") == "lite-erp" else None
    except Exception:  # noqa: BLE001
        return None


def _preflight_ports(dev: bool) -> bool:
    if _port_listening("127.0.0.1", BACKEND_PORT):
        h = _running_erp_health()
        if h and not dev:
            if h.get("database") != "ready" or (uses_bundled_mysql() and not _port_listening(MYSQL_HOST, MYSQL_PORT)):
                raise RuntimeError("ERP 后端已在运行，但数据库不可用。请先运行 .\\service.ps1 stop，再执行 python run.py。")
            ok(f"ERP 已在运行，无需重复启动：访问 http://localhost:{BACKEND_PORT}")
            return True
        if h:
            raise RuntimeError(f"ERP 后端已占用 {BACKEND_PORT} 端口。请先运行 .\\service.ps1 stop，再启动开发模式。")
        raise RuntimeError(f"端口 {BACKEND_PORT} 已被其他程序占用，请先关闭占用进程或修改 BACKEND_PORT。")
    if dev and _port_listening("127.0.0.1", FRONTEND_DEV_PORT):
        raise RuntimeError(f"前端开发端口 {FRONTEND_DEV_PORT} 已被占用。")
    return False


def cmd_start(args: argparse.Namespace) -> int:
    load_project_environment()
    if _preflight_ports(args.dev):
        return 0
    if not args.dev and not ensure_frontend_dist():
        raise RuntimeError("前端 dist 构建失败，生产启动已停止。")
    mysql_started = start_mysql() if uses_bundled_mysql() else (info("检测到外部数据库配置，跳过 bundled MySQL。") or False)
    be, fe = ProcessGroup(), ProcessGroup()
    try:
        be = start_backend(args.dev)
        if args.dev:
            fe = start_frontend_dev()
    except Exception:
        fe.stop_all(); be.stop_all()
        if mysql_started:
            warn("启动未完成，正在停止本次启动的本地 MySQL ...")
            stop_mysql()
        raise
    ok(f"开发模式已启动：前端 http://localhost:{FRONTEND_DEV_PORT}  |  后端 http://localhost:{BACKEND_PORT}" if args.dev else f"生产模式已启动：访问 http://localhost:{BACKEND_PORT}")
    warn("按 Ctrl+C 停止全部服务。")
    ev = threading.Event()
    def _on_sig(_s, _f):
        warn("收到中断信号，正在关闭服务 ...")
        ev.set()
    signal.signal(signal.SIGINT, _on_sig)
    if os.name != "nt":
        signal.signal(signal.SIGTERM, _on_sig)
    try:
        while not ev.is_set():
            if be._procs and be._procs[0].poll() is not None:
                err("后端进程已退出。"); break
            if args.dev and fe._procs and fe._procs[0].poll() is not None:
                err("前端开发服务器已退出。"); break
            ev.wait(1.0)
    finally:
        fe.stop_all(); be.stop_all()
        if mysql_started:
            warn("正在停止本次启动的本地 MySQL ...")
            stop_mysql()
        else:
            ok("MySQL 由其他进程管理，保持运行。")
        ok("全部服务已停止。")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int: stop_mysql(); return 0
def cmd_status(_args: argparse.Namespace) -> int: return status_mysql()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="run.py", description="ErpLite 统一启动入口：一条命令启动前端、后端与本地 MySQL。")
    sub = p.add_subparsers(dest="command")
    sp = sub.add_parser("start", help="启动数据库、后端与前端（默认生产模式）。")
    sp.add_argument("--dev", action="store_true", help="开发模式：另起 Vite 前端开发服务器。")
    sp.set_defaults(func=cmd_start)
    sub.add_parser("stop", help="停止本地 MySQL。").set_defaults(func=cmd_stop)
    sub.add_parser("status", help="查看本地 MySQL 运行状态。").set_defaults(func=cmd_status)
    p.set_defaults(func=cmd_start, dev=False, command="start")
    return p


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except RuntimeError as exc:
        err(str(exc)); return 1
    except KeyboardInterrupt:
        warn("已中断。"); return 130


if __name__ == "__main__":
    raise SystemExit(main())
