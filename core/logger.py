"""
logger.py — Simple, unified logging system for the Agentic Recruiter project.
Writes structured logs to out/app.log and logs to console.
"""
from __future__ import annotations
import logging
from pathlib import Path

LOG_DIR = Path("out")
LOG_FILE = LOG_DIR / "app.log"


def setup_logger(name: str = "recruiter") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger  # Already configured

    logger.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(filename)s:%(lineno)d] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    # Console Handler
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    # File Handler
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    except Exception:
        pass  # Fall back to console only if directory or file creation fails

    return logger


# Default logger instance
logger = setup_logger()
