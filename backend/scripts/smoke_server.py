"""Run a temporary SQLite migration and check a real Uvicorn /health request."""

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from alembic import command
from alembic.config import Config


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        env = os.environ.copy()
        env["DATABASE_URL"] = f"sqlite+pysqlite:///{Path(directory, 'smoke.db').as_posix()}"
        env["JWT_SECRET_KEY"] = "smoke-secret-at-least-32-characters"
        os.environ.update({key: env[key] for key in ("DATABASE_URL", "JWT_SECRET_KEY")})
        config = Config("alembic.ini")
        command.upgrade(config, "head")
        from sqlalchemy import func, select

        from app.core.database import SessionLocal, engine
        from app.models.product import Product
        from scripts.seed_products import main as seed_products

        seed_products()
        seed_products()
        with SessionLocal() as db:
            assert db.scalar(select(func.count(Product.id))) == 10
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        try:
            for _ in range(50):
                if server.poll() is not None:
                    raise RuntimeError(f"Uvicorn exited: {server.stderr.read()}")
                try:
                    with urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                        assert response.status == 200
                        assert response.read() == b'{"status":"ok"}'
                    print("Migration, 10-product seed, and Uvicorn GET /health passed")
                    return
                except (URLError, TimeoutError):
                    time.sleep(0.1)
            raise RuntimeError("Uvicorn did not become ready")
        finally:
            server.terminate()
            server.wait(timeout=5)
            engine.dispose()


if __name__ == "__main__":
    main()
