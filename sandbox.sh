#!/bin/sh
# Запуск из корня проекта на Linux с системным Python и Bubblewrap.
set -eu
if [ "$#" -eq 0 ]; then set -- -m pytest -q -p no:cacheprovider; fi
root=$(pwd -P)
set -- --remount-ro / /venv/bin/python -B "$@"
for file in agent.py eval.py shop.py test_shop.py cases.toml rules.md courses.md shop.sql SKILL.md; do
    set -- --ro-bind "$root/$file" "/app/$file" "$@"
done
exec bwrap --unshare-all --unshare-net --die-with-parent --new-session --cap-drop ALL \
    --clearenv --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib \
    --symlink usr/lib64 /lib64 --dev /dev --tmpfs /tmp --dir /app --chdir /app \
    --ro-bind "$root/.venv" /venv --setenv PATH /venv/bin:/usr/bin \
    --setenv HYPOTHESIS_STORAGE_DIRECTORY /tmp/hypothesis \
    --setenv HOME /tmp --setenv DATA_DIR /tmp/data --setenv PYTHONUTF8 1 "$@"
