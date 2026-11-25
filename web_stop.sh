#!/usr/bin/env bash
# Stop the treenode web service.
exec "$(dirname "${BASH_SOURCE[0]}")/web_service.sh" stop
