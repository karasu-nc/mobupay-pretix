#!/bin/sh
# Instance pretix locale de demonstration, branchee sur Mobupay (simulateur par defaut).
#
#   python devtools/fake_mobupay.py      # dans un premier terminal
#   devtools/demo.sh setup               # base SQLite, organisateur, evenement, billets
#   devtools/demo.sh run                 # pretix sur http://localhost:8347
#   devtools/demo.sh periodic            # rejoue la reprise periodique a la main
#
# Avec l'environnement de test de Mobupay au lieu du simulateur (evenement en mode test) :
#   MOBUPAY_API_BASE=https://api.mobupay.nc MOBUPAY_LIVE_KEY= MOBUPAY_TEST_KEY=sk_test_... devtools/demo.sh setup
#
# Tout est cree dans devtools/.run/ (ignore par git) : supprimer ce dossier repart de zero.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
RUN="$HERE/.run"
PORT=${PRETIX_PORT:-8347}
export PRETIX_CONFIG_FILE="$RUN/pretix.cfg"
export PRETIX_SITE="http://localhost:$PORT"
export DJANGO_SETTINGS_MODULE=devtools.pretix_settings
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

case "$1" in
  setup)
    mkdir -p "$RUN/data"
    cat > "$PRETIX_CONFIG_FILE" <<EOF
[pretix]
instance_name=pretix local (Mobupay)
url=$PRETIX_SITE
currency=XPF
datadir=$RUN/data
# Le simulateur ecoute sur localhost : pretix bloque sinon ces adresses (SSRF).
allow_http_to_private_networks=true

[django]
debug=true

[database]
backend=sqlite3

# Base de l'API Mobupay : reglage de l'instance, jamais de l'evenement.
[mobupay]
api_base=${MOBUPAY_API_BASE:-http://localhost:8765}
EOF
    python -m pretix migrate --noinput
    python -m pretix shell -c "exec(open('$HERE/setup_demo.py').read())"
    ;;
  run)
    exec python -m pretix runserver "$PORT"
    ;;
  periodic)
    exec python -m pretix runperiodic
    ;;
  *)
    echo "usage : $0 setup|run|periodic" >&2
    exit 2
    ;;
esac
