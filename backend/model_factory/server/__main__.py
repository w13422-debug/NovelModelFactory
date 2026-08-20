from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from model_factory.server.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Novel Agent Model Factory local API")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".dev-data"))
    parser.add_argument("--frontend-dist")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    app = create_app(data_dir=args.data_dir, frontend_dist=args.frontend_dist)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
