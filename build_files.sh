#!/bin/bash
set -e

# Use uv to install packages (Vercel's Python is managed by uv)
uv pip install -r requirements.txt --system

# Collect static files
python3 manage.py collectstatic --noinput
