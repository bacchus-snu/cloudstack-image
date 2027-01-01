# shellcheck shell=sh
# What one ssh session runs on the instance, as: sh -c 'THIS' retrofit SHA256 check|apply [DISPLAY]
# The made file comes on standard input. Nothing of it runs before all of it is there.
# For run.sh and make.py, which leave out the comments and join the lines, so: no single quote, and each line whole.
umask 077; sum=$1; shift; file=$(mktemp) || exit 13;
# shellcheck disable=SC2064 # the name is this one, now and later
trap "rm -f \"$file\"" EXIT;
cat >"$file" && printf "%s  %s\n" "$sum" "$file" | sha256sum -c --quiet >&2 || exit 13;
sudo -n bash "$file" "$@"
