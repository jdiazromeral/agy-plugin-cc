#!/bin/bash
# The companion refuses to run outside a git repository.
set -e
git init -q
echo 'x = 1' > app.py
git add app.py
