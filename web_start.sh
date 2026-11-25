#!/usr/bin/env bash
# Start the treenode web service.
exec "$(dirname "${BASH_SOURCE[0]}")/web_service.sh" start
