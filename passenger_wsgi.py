"""
cPanel / Phusion Passenger WSGI entry point for the Flask backend.

In cPanel -> "Setup Python App":
  - Application root: path to this directory
  - Application startup file: passenger_wsgi.py
  - Application Entry point: application
"""

import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Ensure relative paths (.env, templates/, static/) resolve reliably under Passenger
os.chdir(BASE_DIR)

from dotenv import load_dotenv

load_dotenv(os.path.join(BASE_DIR, ".env"))

from app import app as application  # noqa: E402
