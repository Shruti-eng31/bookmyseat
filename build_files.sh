#!/bin/bash
pip install --upgrade pip --break-system-packages
pip install -r requirements.txt --break-system-packages
python3 manage.py collectstatic --noinput
