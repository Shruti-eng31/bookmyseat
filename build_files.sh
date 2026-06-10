#!/bin/bash
set -e
uv pip install -r requirements.txt --system
python3 manage.py collectstatic --noinput
