#!/bin/bash -e
  watch -n 5 '
    pattern="^[^ ]*python[0-9.]* (([^ ]*/)?broker\.py|-m wolfdesk_broker) daemon( |$)"
    if pid=$(pgrep -o -u "$(id -u)" -f "$pattern"); then
      yeet graph query "{ proc(pid: $pid) { pid stat { state rss_bytes num_threads } } }"
    else
      echo "Wolfdesk daemon is stopped"
    fi
  '

