#!/usr/bin/env bash
# Exit on error
set -o errexit

# Install Python requirements
pip install -r requirements.txt

# Collect static files with WhiteNoise
python manage.py collectstatic --no-input

# Apply database migrations
python manage.py migrate

# Seed the Nigerian subject bank (reference catalog only).
# NOTE: seed_cali_school is intentionally NOT run here — it creates demo
# accounts with publicly known passwords and refuses to run with DEBUG off.
python manage.py seed_nigerian_subject_bank
