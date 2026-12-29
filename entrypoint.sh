#!/bin/sh
set -e

node /app/web_service.js &
exec apache2ctl -D FOREGROUND
