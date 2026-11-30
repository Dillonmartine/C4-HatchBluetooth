import logging
import os

import uvicorn

from .config import load_settings


def main():
    logging.basicConfig(
        level=os.environ.get("HATCH_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    s = load_settings()
    uvicorn.run("hatch_rest.api:app", host=s.host, port=s.port, log_level="info")


if __name__ == "__main__":
    main()
