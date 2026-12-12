#!/bin/sh
# Run the audio test suite in parallel (tools/run_tests.py) in the project image. Extra
# arguments go to the runner, for example `test.sh test_bridge` or `test.sh -j 4`.
# The sources are copied into the container (a bind mount from a Windows drive is slow)
# and the working copy stays untouched. From WSL:
#   wsl -u root -e sh /path/to/Music-Sync-Web/backend/audio/tools/test.sh
# JMM_IMAGE selects the image (default jmm-audio:dev). JMM_UID selects the container
# UID (default 1000): Liquidsoap refuses to run as root.
set -eu
repo=$(cd "$(dirname "$0")/.." && pwd)
image=${JMM_IMAGE:-jmm-audio:dev}
exec docker run --rm --user "${JMM_UID:-1000}:1000" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$repo:/src:ro" --entrypoint sh "$image" -c \
    'mkdir /tmp/work && cp -r /src/scripts /src/config /src/tests /src/tools /tmp/work/ \
     && cd /tmp/work && exec python3 tools/run_tests.py "$@"' sh "$@"
