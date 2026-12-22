#!/bin/sh
# launchd/background.sh LABEL PLIST NEW: loads a listener in the user's background domain (user/<uid>) on a Mac
# whose ~/.config/launch-agents/session-type says Background, so it keeps running when nobody is logged in at the
# screen. NEW is the launch file the Makefile rendered; it gains LimitLoadToSessionType Background, which the user
# domain requires and which keeps a desktop login from loading a second copy in gui/<uid>.
#
# The copy already running is stopped first, in either domain, and nothing new loads while one won't stop. When
# launchd won't load the new file, the copy that ran before is loaded again from the file it was loaded from, and
# this fails: a failed move leaves the listener where it was.
label=$1 plist=$2 new=$3
uid=$(id -u)
loaded_path() { launchctl print "$1/$label" 2>/dev/null | sed -n 's/^[[:space:]]*path = //p' | head -1; }

rendered=$(mktemp) && before=$(mktemp) || exit 1
trap 'rm -f "$rendered" "$before"' EXIT
printf '%s\n' "$new" > "$rendered"
plutil -replace LimitLoadToSessionType -string Background "$rendered" || exit 1

if [ "$(loaded_path "user/$uid")" = "$plist" ] && ! launchctl print "gui/$uid/$label" >/dev/null 2>&1 \
   && cmp -s "$rendered" "$plist"; then
  launchctl kickstart -k "user/$uid/$label" || { echo "FAIL: service $label did not restart"; exit 1; }
  echo "service $label restarted"; exit 0
fi

was_domain="" was_path=""
for domain in "user/$uid" "gui/$uid"; do
  was_path=$(loaded_path "$domain")
  [ -n "$was_path" ] && { was_domain=$domain; break; }
done
[ -f "$was_path" ] && cp "$was_path" "$before"

mkdir -p "$(dirname "$plist")"
# The launch file keeps the mode it had, or gets the 644 a plain install writes; the temporary file is 600.
mode=$(stat -f %Lp "$plist" 2>/dev/null || echo 644)
install -m "$mode" "$rendered" "$plist.new" && mv "$plist.new" "$plist" || exit 1
[ "$(stat -f %u "$plist")" = "$uid" ] || { echo "FAIL: $plist is not owned by $(id -un)"; exit 1; }
for domain in "user/$uid" "gui/$uid"; do
  launchctl print "$domain/$label" >/dev/null 2>&1 || continue
  launchctl bootout "$domain/$label" 2>/dev/null
  i=0
  while launchctl print "$domain/$label" >/dev/null 2>&1; do
    i=$((i + 1))
    [ $i -ge 50 ] && { echo "FAIL: $domain/$label did not stop within 10 seconds"; exit 1; }
    sleep 0.2
  done
done
if launchctl bootstrap "user/$uid" "$plist"; then
  echo "service $label started in user/$uid"; exit 0
fi
echo "FAIL: launchd would not load $plist in user/$uid"
if [ -n "$was_domain" ] && [ -s "$before" ]; then
  [ "$was_path" = "$plist" ] && cp "$before" "$plist"
  launchctl bootstrap "$was_domain" "$was_path"
  if [ "$(loaded_path "$was_domain")" = "$was_path" ]; then
    echo "service $label is loaded again in $was_domain from $was_path"
  else
    echo "FAIL: service $label could not be loaded again in $was_domain from $was_path"
  fi
fi
exit 1
