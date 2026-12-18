#!/bin/sh
# Put a saved copy of Agnes's memory back in place on the ZGX.
#
#   ./deploy/restore.sh                               list the copies kept on the server
#   ./deploy/restore.sh agnes-20261218T050000Z.db     restore one of those
#   ./deploy/restore.sh ~/agnes-backups/agnes-....db  restore a copy kept on this machine
#
# Add user@host as a last argument for a server other than the usual one.
#
# What Agnes remembers now is not deleted: it is moved to a replaced-<time> directory
# inside ~/agnes-data on the server. Agnes is stopped for the few seconds this takes.
set -eu

HOST="bob@zgx-8913.local"
COPY=""
for argument in "$@"; do
    case "$argument" in
        *@*) HOST="$argument" ;;
        *) COPY="$argument" ;;
    esac
done

# One SSH connection shared by every step, so a password is asked for only once.
CONTROL="/tmp/agnes-restore-$$"
SSH="ssh -o ControlMaster=auto -o ControlPath=$CONTROL -o ControlPersist=120"
trap '$SSH -O exit "$HOST" 2>/dev/null || true' EXIT

# A container of her own image, with her settings and directories, that is not the
# running server. It is given a name because it would otherwise ask for the server's.
# Standard input is kept away from it: the remote scripts below arrive on standard
# input, and docker would otherwise swallow the rest of them.
ONE_OFF='docker compose run --rm --no-deps -T --name agnes-one-off agnes python -m agnes.backup'

if [ -z "$COPY" ]; then
    echo "==> Copies of Agnes's memory kept on $HOST, newest first"
    $SSH "$HOST" "cd ~/agnes/deploy && $ONE_OFF list </dev/null"
    echo "To restore one:  ./deploy/restore.sh NAME"
    exit 0
fi

NAME=$(basename "$COPY")
case "$NAME" in
    *[!A-Za-z0-9._-]*) echo "That doesn't look like a snapshot's name: $NAME" >&2; exit 1 ;;
esac

if [ -f "$COPY" ]; then
    FROM="this machine ($COPY)"
    # Under another name, so that it is never mistaken for one of the server's own
    # snapshots and tidied away with them.
    REMOTE_NAME="uploaded-$NAME"
else
    FROM="the server"
    REMOTE_NAME="$NAME"
    if ! $SSH "$HOST" "test -f ~/agnes-backups/$NAME"; then
        echo "There is no $NAME on this machine or in ~/agnes-backups on $HOST." >&2
        exit 1
    fi
fi

echo "This replaces what Agnes remembers now with $NAME, from $FROM."
echo "Anything she has learned since that copy was made will no longer be in her memory."
echo "What she remembers now is kept, in a replaced-<time> directory in ~/agnes-data on $HOST."
printf 'Type "restore" to go ahead: '
read -r ANSWER
if [ "$ANSWER" != "restore" ]; then
    echo "Nothing was changed."
    exit 1
fi

if [ -f "$COPY" ]; then
    echo "==> Sending $NAME to $HOST"
    rsync -az -e "$SSH" "$COPY" "$HOST:agnes-backups/$REMOTE_NAME"
fi

echo "==> Restoring on $HOST"
$SSH "$HOST" 'sh -s' <<REMOTE
set -eu
cd ~/agnes/deploy
docker stop agnes-core >/dev/null
RESULT=0
$ONE_OFF restore "/backups/$REMOTE_NAME" </dev/null || RESULT=\$?
case "\$RESULT" in
    0)
        docker start agnes-core >/dev/null
        echo "Agnes is running again." ;;
    3) # refused or failed cleanly: her memory is exactly as it was
        docker start agnes-core >/dev/null
        echo "Nothing was changed, and Agnes is running again."
        exit 1 ;;
    *)
        echo "The restore stopped in a way this script does not recognise. Agnes has been left"
        echo "stopped, because started with no database she would begin a new, empty memory."
        echo "Look in ~/agnes-data on $HOST. If agnes.db is there, 'docker start agnes-core'"
        echo "starts her with it. If it is not, it is in the newest replaced-* directory."
        exit 1 ;;
esac
REMOTE

if [ -f "$COPY" ]; then
    $SSH "$HOST" "rm -f ~/agnes-backups/$REMOTE_NAME"
fi
echo "==> Done."
