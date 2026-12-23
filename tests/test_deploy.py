"""Файлы выкладки: образы закреплены, кнопку релиза жмут только свои, сигналы копий — в Healthchecks."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UZCLOUD = ROOT / "deploy" / "uzcloud"
WORKFLOWS = ROOT / ".github" / "workflows"
PINNED = re.compile(r"^mirror\.gcr\.io/[a-z0-9/._-]+:[0-9][0-9.]*@sha256:[0-9a-f]{64}$")


def images() -> dict[str, list[str]]:
    """Образ → где встречается: compose (image:), backup.sh (*_IMAGE=), проверки (image:)."""
    found: dict[str, list[str]] = {}
    for path in [UZCLOUD / "compose.admin.yml", UZCLOUD / "compose.web.yml", WORKFLOWS / "tests.yml"]:
        for ref in re.findall(r"^\s*image:\s*(\S+)", path.read_text(encoding="utf-8"), re.M):
            if not ref.startswith("${"):  # свой образ сайта — по тегу коммита, собирается в релизе
                found.setdefault(ref, []).append(path.name)
    for ref in re.findall(r"^[A-Z_]+_IMAGE=(\S+)", (UZCLOUD / "backup.sh").read_text(encoding="utf-8"), re.M):
        found.setdefault(ref, []).append("backup.sh")
    return found


def step_block(name: str) -> str:
    """Шаг release.yml целиком — до следующего шага или следующей джобы."""
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    return re.search(rf"- name: {re.escape(name)}\n(.*?)(?=\n      - |\n  [a-z][\w-]*:\n|\Z)", text, re.S).group(1)


def step_script(name: str) -> str:
    """run: шага — как его выполнит GitHub, без отступа YAML."""
    return textwrap.dedent(step_block(name).split("run: |\n", 1)[1])


class ImagesCase(unittest.TestCase):
    def test_images_pinned_through_mirror(self):
        found = images()
        self.assertGreaterEqual(len(found), 3)
        for ref, where in found.items():
            self.assertRegex(ref, PINNED, f"{ref} ({', '.join(where)}): нужна точная версия и digest через mirror.gcr.io")

    def test_one_postgres_everywhere(self):
        postgres = {ref: where for ref, where in images().items() if "/postgres:" in ref}
        self.assertEqual(len(postgres), 1, f"разные PostgreSQL: {postgres}")
        self.assertEqual(sorted(next(iter(postgres.values()))), ["backup.sh", "compose.admin.yml", "tests.yml"])


class WorkflowsCase(unittest.TestCase):
    def test_actions_pinned_by_sha(self):
        for path in WORKFLOWS.glob("*.yml"):
            for ref in re.findall(r"uses:\s*(\S+)", path.read_text(encoding="utf-8")):
                if ref.startswith("./"):
                    continue
                self.assertRegex(ref, r"@[0-9a-f]{40}$", f"{path.name}: {ref} — по SHA коммита, а не по тегу")

    def test_release_gate_comes_first(self):
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        release = text[text.index("\n  release:\n"):]
        steps = re.findall(r"^      - (?:name|uses): (.+)$", release, re.M)
        self.assertEqual(steps[0], "Кто и откуда выкладывает")  # до checkout и до любого SSH
        self.assertIn("vars.RELEASE_ACTORS", text)
        self.assertIn("vars.RELEASE_BRANCH || 'main'", text)

    def test_release_gate_logic(self):
        """Сам шаг проверки — как его выполнит GitHub, с разными логинами и ветками."""
        script = step_script("Кто и откуда выкладывает")

        def run(actor, ref, allowed="Tem4ik69, nsayfullaev2007-dev", branch="uzcloud"):
            env = {"PATH": os.environ["PATH"], "ACTOR": actor, "ALLOWED": allowed, "BRANCH": branch, "GITHUB_REF": ref}
            return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True).returncode

        self.assertEqual(run("tem4ik69", "refs/heads/uzcloud"), 0)           # регистр логина не важен
        self.assertEqual(run("nsayfullaev2007-dev", "refs/heads/uzcloud"), 0)
        self.assertNotEqual(run("xondamirx9", "refs/heads/uzcloud"), 0)       # право записи — не право релиза
        self.assertNotEqual(run("Tem4ik69", "refs/heads/feature"), 0)        # не та ветка
        self.assertNotEqual(run("Tem4ik69", "refs/heads/uzcloud", allowed=""), 0)  # список пуст — никому
        self.assertNotEqual(run("tem4ik", "refs/heads/uzcloud"), 0)          # часть логина не считается

    def test_release_gate_checks_who_pressed(self):
        """При перезапуске github.actor — первый запускавший; проверяется тот, кто нажал."""
        gate = step_block("Кто и откуда выкладывает")
        self.assertIn("ACTOR: ${{ github.triggering_actor }}", gate)
        self.assertNotIn("github.actor }}", gate)

    def test_release_in_production_environment(self):
        """Секреты — окружения production; запись релиза ставит сам GitHub, второй — нет."""
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        release = text[text.index("\n  release:\n"):]
        self.assertRegex(release, r"\n    environment:\n      name: production\n      url: https://")
        self.assertRegex(release, r"\n    permissions:\n(?:      .*\n)*?      deployments: read\n")
        self.assertNotIn("deployments: write", text)
        self.assertNotRegex(text, r'gh api "repos/\$GITHUB_REPOSITORY/deployments" --input')
        self.assertIn("deployments?environment=production&per_page=100", text)  # прошлый релиз — по записям окружения

    def test_secrets_only_in_environment(self):
        """Джоба без окружения: ключ выкладки виден ей — секреты ещё в репозитории, релиз — стоп."""
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        job = text[text.index("\n  secrets:\n"):text.index("\n  release:\n")]
        self.assertNotIn("environment:", job)
        self.assertIn("REPO_LEVEL: >-", job)                              # через env, не в run
        release = text[text.index("\n  release:\n"):]
        checked = set(re.findall(r"secrets\.([A-Z0-9_]+) != ''", job))
        self.assertGreaterEqual(len(checked), 11)
        self.assertEqual(checked, set(re.findall(r"secrets\.([A-Z0-9_]+)", release)))  # новый секрет — и в проверку
        self.assertEqual(job.count("secrets."), len(checked))            # все через != '' и ||
        self.assertIn("\n  release:\n    needs: secrets\n", text)
        script = step_script("Секреты — только в окружении production")
        self.assertNotIn("secrets.", script)

        def run(repo_level):
            env = {"PATH": os.environ["PATH"], "REPO_LEVEL": repo_level}
            return subprocess.run(["bash", "-c", script], env=env, capture_output=True, encoding="utf-8")

        res = run("true")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Repository secrets", res.stdout)
        self.assertEqual(run("false").returncode, 0)

    def test_release_known_hosts(self):
        """Без PROD_KNOWN_HOSTS — стоп; ключи с машин берутся только при подготовке машин."""
        self.assertIn("BOOTSTRAP: ${{ inputs.bootstrap }}", step_block("SSH").split("run: |")[0])
        script = step_script("SSH")
        script = script[script.index("# Ключи машин"):].replace("~/.ssh/known_hosts", '"$KH"')
        # Вместо сети — заглушки: сайт и админка отвечают своими ключами, вызовы — в журнал.
        # STALE=1 — ключи машин сменились, ssh не входит
        stubs = (
            'ssh-keyscan() { echo keyscan >> calls; echo "$HOST ssh-ed25519 WEBKEY"; }\n'
            'ssh() {\n'
            '  echo "ssh $*" >> calls\n'
            '  case "$*" in *ssh-keyscan*) echo "$ADMIN_IP ssh-ed25519 ADMINKEY"; return 0 ;; esac\n'
            '  if [ "${STALE:-}" = 1 ]; then echo "Host key verification failed." >&2; return 255; fi\n'
            '  if [ "${STALE:-}" = denied ]; then echo "deploy@web: Permission denied (publickey)." >&2; return 255; fi\n'
            '}\n'
        )
        pinned = "203.0.113.5 ssh-ed25519 PINNED"

        def run(known, bootstrap, stale="0"):
            with tempfile.TemporaryDirectory() as tmp:
                env = {"PATH": os.environ["PATH"], "HOST": "203.0.113.5", "ADMIN_IP": "10.0.0.6",
                       "BOOTSTRAP_USER": "root", "KNOWN_HOSTS": known, "BOOTSTRAP": bootstrap, "STALE": stale,
                       "KH": "known_hosts", "GITHUB_STEP_SUMMARY": "summary"}
                res = subprocess.run(["bash", "-c", "set -euo pipefail\n" + stubs + script], env=env,
                                     cwd=tmp, capture_output=True, encoding="utf-8")
                read = lambda name: (Path(tmp) / name).read_text(encoding="utf-8") if (Path(tmp) / name).exists() else ""
                return res.returncode, read("known_hosts"), read("summary"), read("calls"), res.stdout

        for bootstrap in ("false", "true"):                              # закреплены — с галочкой и без
            code, known, _, calls, _ = run(pinned, bootstrap)
            self.assertEqual(code, 0)
            self.assertEqual(known.strip(), pinned)
            self.assertNotIn("keyscan", calls)                           # ключи с машин не берутся

        code, _, _, _, out = run(pinned, "false", stale="1")
        self.assertNotEqual(code, 0)                                     # ключи сменились — подсказка
        self.assertIn("удалите переменную PROD_KNOWN_HOSTS", out)

        code, known, _, calls, _ = run(pinned, "true", stale="denied")
        self.assertEqual(code, 0)                                        # другой сбой входа (до подготовки) — дальше
        self.assertEqual(known.strip(), pinned)
        self.assertIn("ssh -o BatchMode=yes web true", calls)

        code, known, _, calls, out = run("", "false")
        self.assertNotEqual(code, 0)                                     # без ключей и без подготовки — стоп
        self.assertEqual((known, calls), ("", ""))                       # и машины не спрашиваем
        self.assertIn("PROD_KNOWN_HOSTS", out)

        code, known, summary, calls, _ = run("", "true")
        self.assertEqual(code, 0)                                        # подготовка новых машин — как раньше
        self.assertIn("WEBKEY", known)
        self.assertIn("ADMINKEY", known)
        self.assertIn("PROD_KNOWN_HOSTS", summary)                       # что сохранить — в сводке


class ReleaseFilesCase(unittest.TestCase):
    """Файлы выкладки у каждой версии свои; Caddyfile проверяется до машины."""

    def test_release_runs_scripts_of_its_version(self):
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        self.assertIn("/opt/codexlab/releases/$TAG", text)
        for script in ("release.sh admin", "release.sh web", "backup.sh db release"):
            self.assertIn(f"/opt/codexlab/releases/$TAG/{script}", text)
        self.assertNotIn("/opt/codexlab/deploy/release.sh", text)  # по ссылке — скрипт прежней версии

    def test_caddy_mounts_checked_caddyfile(self):
        compose = (UZCLOUD / "compose.web.yml").read_text(encoding="utf-8")
        self.assertIn("/caddy:/etc/caddy:ro", compose)
        self.assertNotIn("./caddy:/etc/caddy", compose)         # не каталог версии: туда кладётся непроверенный
        self.assertIn("healthcheck:", compose.split("  web:")[0])  # Caddy — в проверке здоровья релиза

    def test_site_goes_to_database_as_its_role_over_tls(self):
        """Машина сайта — роль codexlab_web, только шифрованным соединением; база шифрование включает."""
        web = (UZCLOUD / "compose.web.yml").read_text(encoding="utf-8")
        admin = (UZCLOUD / "compose.admin.yml").read_text(encoding="utf-8")
        self.assertIn("postgresql://codexlab_web:", web)
        self.assertIn("sslmode=require", web)
        self.assertNotIn("POSTGRES_PASSWORD", web)                 # пароля владельца базы на машине сайта нет
        self.assertIn("- ssl=on", admin)
        self.assertIn("web-db.env", (WORKFLOWS / "release.yml").read_text(encoding="utf-8"))

    def test_caddyfile_validated_in_ci(self):
        self.assertIn("caddy validate", (WORKFLOWS / "tests.yml").read_text(encoding="utf-8"))
        self.assertIn("caddy validate", (UZCLOUD / "release.sh").read_text(encoding="utf-8"))


@unittest.skipUnless(shutil.which("bash"), "нужен bash")
class ReleaseSettingsCase(unittest.TestCase):
    """Шаг «Настройки»: испорченный адрес Healthchecks — стоп до записи на машины."""

    GOOD = "https://hc-ping.com/01234567-89ab-cdef-0123-456789abcdef"

    def run_step(self, **secrets):
        with tempfile.TemporaryDirectory() as tmp:
            ssh = Path(tmp) / "ssh"
            ssh.write_text(f"#!/bin/sh\ncat > /dev/null\necho \"$1\" >> {tmp}/calls\n")
            ssh.chmod(0o755)
            block = step_block("Настройки")
            env = {name: "" for name in re.findall(r"^          ([A-Z0-9_]+): ", block.split("run: |")[0], re.M)}
            env |= {"PATH": f"{tmp}:{os.environ['PATH']}", "SITE_DOMAIN": "new.example", **secrets}
            result = subprocess.run(["bash", "-c", step_script("Настройки")], env=env,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True)
            calls = Path(tmp) / "calls"
            return result, calls.read_text().split() if calls.exists() else []

    def test_good_addresses_pass(self):
        result, calls = self.run_step(HC_PING_DB=self.GOOD, HC_PING_CHECK=self.GOOD,
                                      HC_PING_WEB=self.GOOD, HC_PING_ADMIN=self.GOOD)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("admin", calls)

    def test_no_addresses_pass_with_warning(self):
        result, _ = self.run_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::warning::Нет секретов HC_PING_DB", result.stdout)

    def test_broken_address_stops_before_machines(self):
        broken = [self.GOOD[:30] + "\r\n" + self.GOOD[30:], self.GOOD + "\n", " " + self.GOOD,
                  self.GOOD[:-1], self.GOOD + "/start", "http" + self.GOOD[5:]]
        for name in ["HC_PING_DB", "HC_PING_CHECK", "HC_PING_WEB", "HC_PING_ADMIN"]:
            for value in broken:
                with self.subTest(name=name, value=value):
                    result, calls = self.run_step(**{name: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"::error::Секрет {name}", result.stdout)
                    self.assertEqual(calls, [])


class PingHandler(BaseHTTPRequestHandler):
    hits: list[tuple[str, str]] = []
    answer = b"OK"

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        PingHandler.hits.append((self.path, body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(PingHandler.answer)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("curl"), "нужен curl")
class BackupSignalsCase(unittest.TestCase):
    """backup.sh шлёт /start и /fail в Healthchecks; копия перед релизом — без сигналов."""

    def setUp(self):
        PingHandler.hits = []
        PingHandler.answer = b"OK"
        self.server = HTTPServer(("127.0.0.1", 0), PingHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.home = Path(tempfile.mkdtemp())
        (self.home / "env").mkdir()
        (self.home / "deploy").mkdir()
        base = f"http://127.0.0.1:{self.server.server_port}"
        (self.home / "env" / "backup.env").write_text(
            "S3_ENDPOINT=https://s3.example\nS3_BUCKET=b\nS3_ACCESS_KEY=k\nS3_SECRET_KEY=s\n"
            f"BACKUP_PASSPHRASE=p\nHC_PING_DB={base}/db\nHC_PING_CHECK={base}/check\n")
        # Вместо docker — заглушка: база «не запущена», хранилище «недоступно»
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / "docker").chmod(0o755)
        self.env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CODEXLAB_HOME": str(self.home)}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.home)

    def backup(self, *args):
        return subprocess.run(["bash", str(UZCLOUD / "backup.sh"), *args], env=self.env, capture_output=True, text=True)

    def test_nightly_failure_reaches_healthchecks(self):
        result = self.backup("db")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([path for path, _ in PingHandler.hits], ["/db/start", "/db/fail"])
        self.assertIn("база не запущена", PingHandler.hits[-1][1])

    def test_restore_check_failure_reaches_healthchecks(self):
        result = self.backup("check")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([path for path, _ in PingHandler.hits][0], "/check/start")
        self.assertEqual(PingHandler.hits[-1][0], "/check/fail")

    def test_release_copy_sends_nothing(self):
        self.backup("db", "release")
        self.assertEqual(PingHandler.hits, [])

    def test_no_addresses_no_signals(self):
        env_file = self.home / "env" / "backup.env"
        env_file.write_text("\n".join(l for l in env_file.read_text().splitlines() if not l.startswith("HC_")))
        self.assertNotEqual(self.backup("db").returncode, 0)
        self.assertEqual(PingHandler.hits, [])

    def test_lost_signal_is_logged_without_address(self):
        """Адрес с разрывом строки (как 23.12.2026) — копия идёт дальше, в журнале — предупреждение."""
        env_file = self.home / "env" / "backup.env"
        env_file.write_text(re.sub(r"HC_PING_DB=.*", "HC_PING_DB=$'https://hc-ping.example/se\\r\\ncret'", env_file.read_text()))
        result = self.backup("db")
        self.assertIn("сигнал в Healthchecks не ушёл (curl: код 3)", result.stderr)
        self.assertIn("база не запущена", result.stdout + result.stderr)
        self.assertNotIn("hc-ping.example", result.stdout + result.stderr)

    def test_deleted_check_is_logged(self):
        PingHandler.answer = b"OK (not found)"
        self.assertIn("проверки с таким адресом нет", self.backup("db").stderr)

    def test_delivered_signal_is_silent(self):
        self.assertNotIn("Healthchecks", self.backup("db").stderr)


if __name__ == "__main__":
    unittest.main()


class HealthHandler(BaseHTTPRequestHandler):
    """/api/health машины: роль и бот — из настроек сервера (server.role, server.bot)."""

    def do_GET(self):  # noqa: N802
        import json

        body = json.dumps({"ok": True, "role": self.server.role, "bot": self.server.bot}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("curl"), "нужен curl")
class WatchCase(unittest.TestCase):
    """watch.sh: проверяет машину и шлёт итог в Healthchecks — успех или /fail с причинами."""

    def setUp(self):
        PingHandler.hits = []
        PingHandler.answer = b"OK"
        self.servers = []
        self.ping = self._serve(PingHandler, "127.0.0.1", 0)
        self.web = self._serve(HealthHandler, "127.0.0.1", 0, role="web", bot=False)
        self.port = self.web.server_port
        self.home = Path(tempfile.mkdtemp())
        (self.home / "env").mkdir()
        (self.home / "env" / "compose.env").write_text("ADMIN_IP=127.0.0.2\n")
        (self.home / "env" / "watch.env").write_text(
            f"HC_PING_WATCH=http://127.0.0.1:{self.ping.server_port}/m\n")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.docker(ok=True)

    def _serve(self, handler, host, port, **attrs):
        server = HTTPServer((host, port), handler)
        for name, value in attrs.items():
            setattr(server, name, value)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return server

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        shutil.rmtree(self.home)

    def docker(self, ok: bool):
        """Заглушка docker: контейнер базы есть, pg_isready — да или нет."""
        (self.bin / "docker").write_text(
            "#!/bin/sh\nif [ \"$1\" = ps ]; then echo db1; exit 0; fi\n" + ("exit 0\n" if ok else "exit 1\n"))
        (self.bin / "docker").chmod(0o755)

    def watch(self, role, disk_max=100):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "CODEXLAB_HOME": str(self.home),
               "WATCH_PORT": str(self.port), "WATCH_DISK_MAX": str(disk_max),
               "WATCH_CADDY_ADMIN": f"http://127.0.0.1:{self.port}/config/"}
        return subprocess.run(["bash", str(UZCLOUD / "watch.sh"), role], env=env, capture_output=True, text=True)

    def test_web_all_good(self):
        self._serve(HealthHandler, "127.0.0.2", self.port, role="admin", bot=True)
        result = self.watch("web")
        self.assertEqual(result.returncode, 0, result.stdout)
        [(path, body)] = PingHandler.hits
        self.assertEqual(path, "/m")
        self.assertIn("всё в порядке", body)
        self.assertIn("админка по частной сети — да", body)

    def test_web_admin_down_and_disk_full(self):
        result = self.watch("web", disk_max=0)        # машины админки нет на 127.0.0.2
        self.assertNotEqual(result.returncode, 0)
        [(path, body)] = PingHandler.hits
        self.assertEqual(path, "/m/fail")
        self.assertIn("admin не отвечает", body)
        self.assertIn("диск заполнен", body)

    def test_admin_bot_off_and_database_down(self):
        self.web.role = "admin"                       # админка — на ADMIN_IP; здесь 127.0.0.2
        self._serve(HealthHandler, "127.0.0.2", self.port, role="admin", bot=False)
        (self.home / "env" / "app.env").write_text("BOT_TOKEN=123:abc\n")
        self.docker(ok=False)
        result = self.watch("admin")
        self.assertNotEqual(result.returncode, 0)
        [(path, body)] = PingHandler.hits
        self.assertEqual(path, "/m/fail")
        self.assertIn("бот выключен", body)
        self.assertIn("база не принимает соединения", body)
        self.assertNotIn("123:abc", body)             # токен — не в сигнал

    def test_no_address_no_signal(self):
        (self.home / "env" / "watch.env").unlink()
        result = self.watch("web")
        self.assertNotEqual(result.returncode, 0)    # админки нет — сбой, но слать некуда
        self.assertEqual(PingHandler.hits, [])
        self.assertIn("ОШИБКА web", result.stdout)

    def test_lost_signal_is_logged(self):
        self._serve(HealthHandler, "127.0.0.2", self.port, role="admin", bot=True)
        PingHandler.answer = b"OK (not found)"
        result = self.watch("web")
        self.assertEqual(result.returncode, 0)       # код — о машине, не о сигнале
        self.assertIn("проверки с таким адресом нет", result.stderr)
        (self.home / "env" / "watch.env").write_text("HC_PING_WATCH=http://127.0.0.1:1/secret\n")
        result = self.watch("web")
        self.assertEqual(result.returncode, 0)
        self.assertIn("сигнал в Healthchecks не ушёл", result.stderr)
        self.assertNotIn("/secret", result.stdout + result.stderr)

