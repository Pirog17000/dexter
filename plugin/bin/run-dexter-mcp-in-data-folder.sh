#!/bin/sh
set -eu
exec sh "$PLUGIN_ROOT/bin/run-dexter-mcp.sh" "$PLUGIN_DATA"
